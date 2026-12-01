"""Authenticated model configuration and durable invocation boundaries, with short transactions."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequest, AccessScope, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.intelligence.chatgpt_local import ChatGPTLocal
from aris.intelligence.chatgpt_schemas import PersonalChatGPTView
from aris.intelligence.conversation_context import context_history
from aris.intelligence.conversation_purpose import PURPOSE_ROLES, allows_tool, primary_role
from aris.intelligence.credential_vault import PrivateModelVault
from aris.intelligence.dialogue_lifecycle import (
    CloseModelConversation,
    ending,
    saved_limits,
    usage_ending,
)
from aris.intelligence.model_evidence import (
    ConversationPurpose,
    ModelParentReference,
    ModelReadEvidence,
    ModelRunDetails,
)
from aris.intelligence.model_pricing import saved_pricing
from aris.intelligence.model_records import (
    ModelConnectionRow,
    ModelConversationRow,
    ModelInvocationRow,
    ModelRunRow,
)
from aris.intelligence.model_recovery import recovery_parent
from aris.intelligence.model_repo import ModelRepository
from aris.intelligence.model_schemas import ModelConnection, ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import (
    AskModel,
    ModelConnectionView,
    ModelConversationPage,
    ModelConversationSummary,
    ModelConversationUsage,
    ModelConversationView,
    ModelRunSummary,
    ModelRunView,
    ModelUsageView,
    ModelWorkspaceView,
    RenameModelConversation,
    SaveModelConnection,
    SavePersonalChatGPT,
)
from aris.intelligence.oidc import OAuthUnavailable
from aris.intelligence.workspace_budget import (
    daily_budget_summary,
    daily_budget_view,
    require_daily_budget,
)
from aris.intelligence.workspace_budget_repo import WorkspaceBudgetRepository
from aris.intelligence.workspace_budget_schemas import (
    SaveWorkspaceDailyBudget,
    WorkspaceDailyBudgetView,
)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class ModelExecution:
    run: ModelRunView
    owner_id: UUID
    configuration: ModelConnection
    credential: SecretStr | None = field(repr=False)
    credential_id: UUID
    history: tuple[ModelMessage, ...] = field(default=(), repr=False)
    timezone: str = "UTC"


class ModelWorkspaceService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        vault: PrivateModelVault,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        chatgpt: ChatGPTLocal | None = None,
    ) -> None:
        self.sessions, self.namespace, self.vault, self.clock = sessions, namespace, vault, clock
        self.access = AccessService(sessions)
        self.chatgpt = chatgpt

    def principal(
        self, db: Session, actor: ExternalCommandActor, *, admin: bool = False
    ) -> UserPrincipal:
        if (actor.subject.provider, actor.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ):
            raise DomainError("PERMISSION_DENIED", "Model workspace identity differs", 403)
        principal = self.access.resolve_external_in_transaction(db, actor.subject)
        if principal is None:
            raise DomainError(
                "PERMISSION_DENIED", "Current model workspace identity is unavailable", 403
            )
        if admin:
            self.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=principal.user_id,
                    permission="identity.manage",
                    scope=AccessScope(type="global", id="*"),
                ),
            )
        return principal

    def actor(self, db: Session, actor: ExternalCommandActor, *, admin: bool = False) -> UUID:
        return self.principal(db, actor, admin=admin).user_id

    def _admin(self, db: Session, actor: ExternalCommandActor) -> bool:
        try:
            self.actor(db, actor, admin=True)
            return True
        except DomainError as error:
            if error.code != "PERMISSION_DENIED":
                raise
            return False

    @staticmethod
    def connection_view(row: ModelConnectionRow, owner: UUID, admin: bool) -> ModelConnectionView:
        configuration = ModelConnection.model_validate_json(row.configuration)
        owned = row.owner_id == str(owner)
        editable = owned or (admin and configuration.protocol != "chatgpt_responses")
        return ModelConnectionView(
            id=row.id,
            label=row.label,
            protocol=configuration.protocol,
            model=configuration.model,
            version=row.version,
            enabled=row.enabled,
            shared=row.shared,
            owned=owned,
            editable=editable,
            configuration=configuration if editable else None,
            pricing=saved_pricing(row.pricing) if editable else None,
        )

    def workspace(self, actor: ExternalCommandActor) -> ModelWorkspaceView:
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner, admin = self.actor(db, actor), self._admin(db, actor)
            repo = ModelRepository(db, self.namespace)
            rows = repo.connections(owner, admin=admin)
            active = repo.active_run(owner)
            legacy = repo.history(owner, legacy_only=True)
            conversations = repo.conversations(owner)
            view = ModelWorkspaceView(
                connections=tuple(self.connection_view(row, owner, admin) for row in rows),
                can_manage_shared=admin,
                budget=daily_budget_summary(db, self.namespace),
                active_run=self.run_view(active) if active is not None else None,
                recent_runs=tuple(
                    ModelRunSummary(
                        id=row.id,
                        prompt_excerpt=row.prompt[:160],
                        state=row.state,
                        created_at=utc(row.created_at),
                    )
                    for row in legacy
                ),
                conversations=tuple(
                    self.conversation_view(row, repo) for row in conversations[:20]
                ),
                conversations_more=len(conversations) > 20,
            )
        if self.chatgpt is not None:
            view = view.model_copy(
                update={"chatgpt": self.chatgpt.view(owner, self.personal_chatgpt_id(owner))}
            )
        return view

    def current_owner(self, actor: ExternalCommandActor) -> UUID:
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            return self.actor(db, actor)

    def daily_budget(self, actor: ExternalCommandActor) -> WorkspaceDailyBudgetView:
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            self.actor(db, actor)
            return daily_budget_view(db, self.namespace, self.clock(), admin=self._admin(db, actor))

    def save_daily_budget(
        self, actor: ExternalCommandActor, request: SaveWorkspaceDailyBudget
    ) -> WorkspaceDailyBudgetView:
        request = SaveWorkspaceDailyBudget.model_validate(request.model_dump())
        try:
            with self.sessions.begin() as db:
                transaction_budget(db, 100, 1500, 6000)
                owner = self.actor(db, actor, admin=True)
                repo = WorkspaceBudgetRepository(db, self.namespace)
                repo.lock()
                now = self.clock()
                repo.save(request, owner, now)
                if self.actor(db, actor, admin=True) != owner:
                    raise DomainError("PERMISSION_DENIED", "Model administrator changed", 403)
                db.add(
                    AuditEntry(
                        id=str(uuid4()),
                        actor=str(owner),
                        action="model.daily_budget_saved",
                        target=self.namespace.model_dump_json(),
                        request_id=actor.request_id,
                        recorded_at=now,
                        changes={
                            "version": request.expected_version + 1,
                            "settings": request.settings.model_dump(mode="json"),
                        },
                    )
                )
                db.flush()
                return daily_budget_view(db, self.namespace, now, admin=True)
        except IntegrityError:
            raise DomainError("CONFLICT", "Daily model budget changed; reload it", 409) from None

    def personal_chatgpt_id(self, owner: UUID) -> UUID:
        return uuid5(
            owner, "aris-chatgpt:" + self.namespace.provider + ":" + self.namespace.namespace
        )

    def require_chatgpt(self) -> ChatGPTLocal:
        if self.chatgpt is None:
            raise DomainError("MODEL_OAUTH_REQUIRED", "ChatGPT connection is unavailable", 503)
        return self.chatgpt

    def save_chatgpt(
        self, actor: ExternalCommandActor, request: SavePersonalChatGPT
    ) -> ModelConnectionView:
        owner = self.current_owner(actor)
        identifier = self.personal_chatgpt_id(owner)
        self.require_chatgpt().require_model(owner, identifier, request.model)
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            if self.actor(db, actor) != owner:
                raise DomainError("PERMISSION_DENIED", "Model identity changed", 403)
            repo = ModelRepository(db, self.namespace)
            row = repo.connection(identifier, lock=True)
            if request.expected_version != (row.version if row else 0):
                raise DomainError("CONFLICT", "ChatGPT connection changed; reload it", 409)
            if row is not None and row.owner_id != str(owner):
                raise DomainError("PERMISSION_DENIED", "ChatGPT connection is personal", 403)
            now = self.clock()
            if row is None:
                row = ModelConnectionRow(
                    id=str(identifier),
                    owner_id=str(owner),
                    identity_provider=self.namespace.provider,
                    identity_namespace=self.namespace.namespace,
                    created_at=now,
                    version=0,
                )
                db.add(row)
            row.label = request.label.strip() or "My ChatGPT"
            row.configuration = ModelConnection(
                protocol="chatgpt_responses",
                base_url="https://api.openai.com/v1",
                model=request.model,
            ).model_dump_json()
            row.credential_id, row.enabled, row.shared = str(identifier), True, False
            row.version, row.updated_at = row.version + 1, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(owner),
                    action="model.chatgpt_selected",
                    target=row.id,
                    request_id=actor.request_id,
                    recorded_at=now,
                    changes={"version": row.version, "model": request.model, "shared": False},
                )
            )
            db.flush()
            return self.connection_view(row, owner, False)

    def disconnect_chatgpt(self, actor: ExternalCommandActor) -> PersonalChatGPTView:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            identifier = self.personal_chatgpt_id(owner)
            row = ModelRepository(db, self.namespace).connection(identifier, lock=True)
            if row is not None:
                if row.owner_id != str(owner):
                    raise DomainError("PERMISSION_DENIED", "ChatGPT connection is personal", 403)
                row.enabled, row.version, row.updated_at = False, row.version + 1, self.clock()
                db.add(
                    AuditEntry(
                        id=str(uuid4()),
                        actor=str(owner),
                        action="model.chatgpt_disconnected",
                        target=row.id,
                        request_id=actor.request_id,
                        recorded_at=self.clock(),
                        changes={"version": row.version, "enabled": False},
                    )
                )
        return self.require_chatgpt().sign_out(owner, identifier)

    def credential(self, execution: ModelExecution) -> SecretStr:
        if execution.credential is not None:
            return execution.credential
        try:
            return self.require_chatgpt().oauth.access_token(
                execution.owner_id, execution.credential_id
            )
        except OAuthUnavailable:
            raise DomainError(
                "MODEL_OAUTH_REQUIRED", "Reconnect your ChatGPT account", 503
            ) from None

    def save_connection(
        self, actor: ExternalCommandActor, request: SaveModelConnection
    ) -> ModelConnectionView:
        request = SaveModelConnection.model_validate(request.model_dump())
        if request.configuration.protocol == "chatgpt_responses":
            raise DomainError(
                "MODEL_OAUTH_REQUIRED", "Connect ChatGPT through its local authorization flow", 422
            )
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor, admin=True)
            repo = ModelRepository(db, self.namespace)
            row = repo.connection(request.connection_id, lock=True)
            if request.expected_version != (row.version if row is not None else 0):
                raise DomainError("CONFLICT", "Model connection changed; review it again", 409)
            if (
                row is not None
                and ModelConnection.model_validate_json(row.configuration).protocol
                != request.configuration.protocol
            ):
                raise DomainError(
                    "CONFLICT", "Create a separate connection for another protocol", 409
                )
            if row is not None and row.pricing is not None:
                previous = ModelConnection.model_validate_json(row.configuration)
                target = request.configuration
                if (
                    (previous.base_url, previous.model) != (target.base_url, target.model)
                    and request.pricing is None
                    and not request.clear_pricing
                ):
                    raise DomainError(
                        "MODEL_PRICING_REVIEW_REQUIRED",
                        "Review token rates when changing the model or endpoint",
                        409,
                    )
            if row is None and len(repo.connections(owner, admin=True)) >= 32:
                raise DomainError(
                    "MODEL_CONNECTION_LIMIT", "Remove an unused model connection first", 422
                )
            credential_owner = UUID(row.owner_id) if row is not None else owner
            credential_id = UUID(row.credential_id) if row is not None else uuid4()
            if request.credential is not None:
                credential_id = uuid4()
                self.vault.write(
                    credential_owner,
                    credential_id,
                    {"api_key": request.credential.get_secret_value()},
                )
            elif row is None:
                raise DomainError("MODEL_CREDENTIAL_REQUIRED", "Enter the provider API key", 422)
            now = self.clock()
            if row is None:
                row = ModelConnectionRow(
                    id=str(request.connection_id),
                    owner_id=str(owner),
                    identity_provider=self.namespace.provider,
                    identity_namespace=self.namespace.namespace,
                    created_at=now,
                    version=0,
                )
                db.add(row)
            row.label, row.configuration = request.label, request.configuration.model_dump_json()
            if request.pricing is not None:
                row.pricing = request.pricing.model_dump_json()
            elif request.clear_pricing:
                row.pricing = None
            row.credential_id, row.shared, row.enabled = (
                str(credential_id),
                request.shared,
                request.enabled,
            )
            row.version, row.updated_at = row.version + 1, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(owner),
                    action="model.connection_saved",
                    target=row.id,
                    request_id=actor.request_id,
                    recorded_at=now,
                    changes={
                        "version": row.version,
                        "protocol": request.configuration.protocol,
                        "shared": row.shared,
                        "enabled": row.enabled,
                        "pricing_changed": request.pricing is not None or request.clear_pricing,
                    },
                )
            )
            db.flush()
            return self.connection_view(row, owner, True)

    @staticmethod
    def run_view(row: ModelRunRow) -> ModelRunView:
        details = ModelRunDetails.model_validate_json(row.result_details)
        return ModelRunView.model_validate(
            {
                "id": row.id,
                "connection_id": row.connection_id,
                "conversation_id": row.conversation_id,
                "turn_index": row.turn_index,
                "context_turns": row.context_turns,
                "context_omitted": row.context_omitted,
                "evidence": details.evidence,
                "purpose": details.purpose,
                "parent": details.parent,
                "state": row.state,
                "prompt": row.prompt,
                "answer": row.answer,
                "error_code": row.error_code,
                "created_at": utc(row.created_at),
                "finished_at": utc(row.finished_at) if row.finished_at is not None else None,
            }
        )

    def conversation_view(
        self, row: ModelConversationRow, repo: ModelRepository
    ) -> ModelConversationSummary:
        limits = saved_limits(row.dialogue_limits)
        conclusion = ending(limits, row.version, row.closed_at, row.closed_reason, self.clock())
        if conclusion is None and limits is not None and (limits.max_tokens or limits.max_cost_usd):
            _, totals, in_progress = repo.conversation_usage(UUID(row.owner_id), UUID(row.id))
            conclusion = usage_ending(limits, totals, in_progress)
        return ModelConversationSummary(
            id=row.id,
            connection_id=row.connection_id,
            title=row.title,
            version=row.version,
            updated_at=utc(row.updated_at),
            limits=limits,
            ending=conclusion,
        )

    @staticmethod
    def connection_boundary(row: ModelConnectionRow) -> str:
        config = ModelConnection.model_validate_json(row.configuration)
        return fingerprint(
            json.dumps(
                [
                    config.protocol,
                    config.base_url.rstrip("/"),
                    config.model,
                    config.anthropic_version if config.protocol == "anthropic_messages" else None,
                ]
            )
        )

    def conversations(
        self,
        actor: ExternalCommandActor,
        *,
        before: datetime | None = None,
        before_id: UUID | None = None,
        search: str = "",
        purpose: ConversationPurpose | None = None,
    ) -> ModelConversationPage:
        if (before is None) != (before_id is None):
            raise DomainError("VALIDATION_ERROR", "Use both conversation cursor fields", 422)
        if not isinstance(search, str) or len(search) > 80:
            raise DomainError("VALIDATION_ERROR", "Search titles with at most 80 characters", 422)
        if purpose is not None and (not isinstance(purpose, str) or purpose not in PURPOSE_ROLES):
            raise DomainError("VALIDATION_ERROR", "Choose a known dialogue purpose", 422)
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            repo = ModelRepository(db, self.namespace)
            rows = repo.conversations(
                self.actor(db, actor), before, before_id, search=search.strip(), purpose=purpose
            )
            items = tuple(self.conversation_view(row, repo) for row in rows[:20])
            return ModelConversationPage(
                items=items,
                before=items[-1].updated_at if len(rows) > 20 else None,
                before_id=items[-1].id if len(rows) > 20 else None,
            )

    def rename_conversation(
        self, actor: ExternalCommandActor, request: RenameModelConversation
    ) -> ModelConversationSummary:
        request = RenameModelConversation.model_validate(request.model_dump())
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            repo = ModelRepository(db, self.namespace)
            row = repo.conversation(owner, request.conversation_id, lock=True)
            if row is None:
                raise DomainError("NOT_FOUND", "Conversation was not found", 404)
            if row.title == request.title:
                return self.conversation_view(row, repo)
            if row.version != request.expected_version or row.title != request.expected_title:
                raise DomainError(
                    "MODEL_CONVERSATION_CHANGED", "Reload this conversation before renaming it", 409
                )
            row.title = request.title
            row.updated_at = self.clock()
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(owner),
                    action="model.conversation_renamed",
                    target=row.id,
                    request_id=actor.request_id,
                    recorded_at=self.clock(),
                    changes={"version": row.version},
                )
            )
            return self.conversation_view(row, repo)

    def read_conversation(
        self, actor: ExternalCommandActor, identifier: UUID, *, before_turn: int | None = None
    ) -> ModelConversationView:
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            repo = ModelRepository(db, self.namespace)
            row = repo.conversation(owner, identifier)
            if row is None:
                raise DomainError("NOT_FOUND", "Conversation was not found", 404)
            rows = repo.conversation_runs(owner, identifier, before_turn)
            connection = repo.connection(UUID(row.connection_id))
            summary = self.conversation_view(row, repo)
            same_connection = False
            try:
                current = self.usable(connection, owner)
                same_connection = self.connection_boundary(current) == row.connection_boundary
            except DomainError:
                pass
            return ModelConversationView(
                conversation=summary,
                runs=tuple(self.run_view(run) for run in reversed(rows[:4])),
                before_turn=rows[3].turn_index if len(rows) > 4 else None,
                can_continue=same_connection and summary.ending is None,
                can_restart=same_connection if summary.ending is not None else None,
                purpose=self.conversation_purpose(repo, owner, identifier),
                parent=self.conversation_parent(repo, owner, identifier),
            )

    def conversation_usage(
        self, actor: ExternalCommandActor, identifier: UUID
    ) -> ModelConversationUsage:
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            repo = ModelRepository(db, self.namespace)
            if repo.conversation(owner, identifier) is None:
                raise DomainError("NOT_FOUND", "Conversation was not found", 404)
            questions, totals, in_progress = repo.conversation_usage(owner, identifier)
            return ModelConversationUsage(
                conversation_id=identifier,
                accepted_questions=questions,
                totals=totals,
                in_progress=in_progress,
                read_at=utc(self.clock()),
            )

    def close_conversation(
        self, actor: ExternalCommandActor, request: CloseModelConversation
    ) -> ModelConversationSummary:
        request = CloseModelConversation.model_validate(request.model_dump())
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            repo = ModelRepository(db, self.namespace)
            row = repo.conversation(owner, request.conversation_id, lock=True)
            if row is None:
                raise DomainError("NOT_FOUND", "Conversation was not found", 404)
            if row.version != request.expected_version:
                raise DomainError(
                    "MODEL_CONVERSATION_CHANGED", "Reload this conversation before ending it", 409
                )
            current = repo.active_run(owner)
            if current is not None and current.conversation_id == row.id:
                raise DomainError("MODEL_BUSY", "Stop the current answer before ending it", 409)
            view = self.conversation_view(row, repo)
            if view.ending is not None:
                return view
            now = utc(self.clock())
            if now < utc(row.updated_at):
                raise DomainError("MODEL_CONVERSATION_UNAVAILABLE", "Dialogue clock differs", 503)
            row.closed_at, row.closed_reason, row.updated_at = now, "owner_ended", now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(owner),
                    action="model.conversation_ended",
                    target=row.id,
                    request_id=actor.request_id,
                    recorded_at=now,
                    changes={"version": row.version, "reason": "owner_ended"},
                )
            )
            db.flush()
            return self.conversation_view(row, repo)

    @staticmethod
    def conversation_purpose(
        repo: ModelRepository, owner: UUID, identifier: UUID
    ) -> ConversationPurpose:
        details = repo.conversation_details(owner, identifier)
        if details is None:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Conversation purpose is unavailable", 503)
        return ModelRunDetails.model_validate_json(details).purpose

    @staticmethod
    def conversation_parent(
        repo: ModelRepository, owner: UUID, identifier: UUID
    ) -> ModelParentReference | None:
        details = repo.conversation_details(owner, identifier)
        if details is None:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Conversation ancestry is unavailable", 503)
        return ModelRunDetails.model_validate_json(details).parent

    def branch_parent(
        self,
        repo: ModelRepository,
        owner: UUID,
        request: AskModel,
        connection: ModelConnectionRow,
    ) -> tuple[ConversationPurpose, ModelParentReference]:
        assert request.parent_conversation_id is not None and request.parent_turn is not None
        source = repo.conversation(owner, request.parent_conversation_id)
        if source is None:
            raise DomainError("NOT_FOUND", "Source conversation was not found", 404)
        if not repo.completed_turn(owner, request.parent_conversation_id, request.parent_turn):
            raise DomainError(
                "MODEL_CONVERSATION_CHANGED", "Choose a completed answer to branch", 409
            )
        if not request.confirm_model_change and (
            source.connection_id != connection.id
            or source.connection_boundary != self.connection_boundary(connection)
        ):
            raise DomainError(
                "MODEL_CONVERSATION_CHANGED",
                "The source model changed; start a new conversation",
                409,
            )
        purpose = self.conversation_purpose(repo, owner, request.parent_conversation_id)
        if request.purpose is not None and request.purpose != purpose:
            raise DomainError(
                "MODEL_CONVERSATION_CHANGED", "A branch keeps the source purpose", 409
            )
        original_parent = self.conversation_parent(repo, owner, request.parent_conversation_id)
        depth = original_parent.depth + 1 if original_parent else 1
        if depth > 8:
            raise DomainError(
                "MODEL_CONVERSATION_CHANGED", "Branch depth reached; start a new conversation", 409
            )
        total = repo.completed_count(owner, request.parent_conversation_id, request.parent_turn + 1)
        return purpose, ModelParentReference(
            conversation_id=request.parent_conversation_id,
            through_turn=request.parent_turn,
            depth=depth,
            history_turns=total + (original_parent.history_turns if original_parent else 0),
            model_change_confirmed=request.confirm_model_change,
        )

    @staticmethod
    def usable(row: ModelConnectionRow | None, owner: UUID) -> ModelConnectionRow:
        if row is None or not row.enabled or (row.owner_id != str(owner) and not row.shared):
            raise DomainError(
                "MODEL_CONNECTION_UNAVAILABLE", "Choose an available model connection", 403
            )
        if (
            ModelConnection.model_validate_json(row.configuration).protocol == "chatgpt_responses"
            and row.shared
        ):
            raise DomainError(
                "MODEL_CONNECTION_UNAVAILABLE", "ChatGPT connections are personal", 403
            )
        return row

    def submit(self, actor: ExternalCommandActor, request: AskModel) -> tuple[ModelRunView, bool]:
        # Omitted optional fields keep the exact fingerprint of pre-conversation requests.
        digest = fingerprint(request.model_dump_json(exclude_none=True))
        try:
            with self.sessions.begin() as db:
                transaction_budget(db, 100, 1500, 6000)
                owner = self.actor(db, actor)
                repo = ModelRepository(db, self.namespace)
                previous = repo.request(owner, request.client_request_id)
                if previous is not None:
                    if previous.input_fingerprint != digest:
                        raise DomainError(
                            "CONFLICT", "This request identifier was already used", 409
                        )
                    return self.run_view(previous), False
                connection = self.usable(repo.connection(request.connection_id), owner)
                if (
                    request.expected_connection_version is not None
                    and connection.version != request.expected_connection_version
                ):
                    raise DomainError(
                        "MODEL_CONNECTION_CHANGED", "The selected model connection changed", 409
                    )
                now = self.clock()
                require_daily_budget(db, self.namespace, now)
                if request.conversation_id is None:
                    limits = request.dialogue_limits
                    if (
                        limits is not None
                        and limits.accept_until is not None
                        and not (
                            now + timedelta(minutes=1)
                            <= limits.accept_until
                            <= now + timedelta(days=30)
                        )
                    ):
                        raise DomainError(
                            "VALIDATION_ERROR",
                            "Choose a dialogue deadline one minute to thirty days from now",
                            422,
                        )
                    parent = None
                    purpose = request.purpose or "resources"
                    if request.parent_conversation_id is not None:
                        purpose, parent = self.branch_parent(repo, owner, request, connection)
                    elif request.recover_run_id is not None:
                        recovered = recovery_parent(repo, owner, request.recover_run_id)
                        if request.purpose is not None and request.purpose != recovered.purpose:
                            raise DomainError(
                                "MODEL_CONVERSATION_CHANGED",
                                "Recovery keeps its original purpose",
                                409,
                            )
                        purpose, parent = recovered.purpose, recovered.parent
                    conversation = ModelConversationRow(
                        id=str(uuid4()),
                        owner_id=str(owner),
                        identity_provider=self.namespace.provider,
                        identity_namespace=self.namespace.namespace,
                        connection_id=connection.id,
                        connection_boundary=self.connection_boundary(connection),
                        title=request.prompt[:96],
                        version=1,
                        created_at=now,
                        updated_at=now,
                        dialogue_limits=limits.model_dump_json() if limits is not None else None,
                    )
                    db.add(conversation)
                    db.flush()
                else:
                    existing = repo.conversation(owner, request.conversation_id, lock=True)
                    if existing is None:
                        raise DomainError("NOT_FOUND", "Conversation was not found", 404)
                    conversation = existing
                    if self.conversation_view(conversation, repo).ending is not None:
                        raise DomainError(
                            "MODEL_CONVERSATION_ENDED",
                            "This dialogue has ended; start another",
                            409,
                        )
                    purpose = self.conversation_purpose(repo, owner, request.conversation_id)
                    parent = self.conversation_parent(repo, owner, request.conversation_id)
                    if request.purpose is not None and request.purpose != purpose:
                        raise DomainError(
                            "MODEL_CONVERSATION_CHANGED",
                            "Start a new conversation to change its purpose",
                            409,
                        )
                    if (
                        conversation.connection_id != connection.id
                        or conversation.connection_boundary != self.connection_boundary(connection)
                    ):
                        raise DomainError(
                            "MODEL_CONVERSATION_CHANGED",
                            "This conversation uses a different model; start a new conversation",
                            409,
                        )
                    if (
                        conversation.version != request.expected_version
                        or conversation.version >= 2000
                    ):
                        raise DomainError(
                            "MODEL_CONVERSATION_CHANGED",
                            "Reload this conversation before continuing",
                            409,
                        )
                    if not repo.advance_conversation(conversation, request.expected_version, now):
                        raise DomainError(
                            "MODEL_CONVERSATION_CHANGED",
                            "Reload this conversation before continuing",
                            409,
                        )
                row = ModelRunRow(
                    id=str(uuid4()),
                    owner_id=str(owner),
                    identity_provider=self.namespace.provider,
                    identity_namespace=self.namespace.namespace,
                    host_id=self.vault.host_id,
                    client_request_id=str(request.client_request_id),
                    connection_id=connection.id,
                    connection_version=connection.version,
                    conversation_id=conversation.id,
                    turn_index=conversation.version,
                    input_fingerprint=digest,
                    prompt=request.prompt,
                    answer="",
                    result_details=ModelRunDetails(purpose=purpose, parent=parent).model_dump_json(
                        exclude_defaults=True
                    ),
                    state="pending",
                    created_at=now,
                )
                db.add(row)
                db.flush()
                return self.run_view(row), True
        except (IntegrityError, DomainError) as error:
            # Re-enter through current authorization after a concurrent duplicate commit.
            with self.sessions() as db:
                transaction_budget(db, 100, 1500, 6000)
                owner = self.actor(db, actor)
                previous = ModelRepository(db, self.namespace).request(
                    owner, request.client_request_id
                )
                if previous is not None and previous.input_fingerprint == digest:
                    return self.run_view(previous), False
            if isinstance(error, DomainError):
                raise
            raise DomainError(
                "MODEL_BUSY", "Wait for your current answer before sending another question", 409
            ) from None

    def read_run(self, actor: ExternalCommandActor, run_id: UUID) -> ModelRunView:
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            row = ModelRepository(db, self.namespace).run(self.actor(db, actor), run_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Model answer was not found", 404)
            return self.run_view(row)

    def usage(
        self,
        actor: ExternalCommandActor,
        start: datetime,
        end: datetime,
        *,
        workspace: bool = False,
    ) -> ModelUsageView:
        if start.tzinfo is None or end.tzinfo is None or start >= end or end > self.clock():
            raise DomainError("VALIDATION_ERROR", "Choose a valid model usage period", 422)
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor, admin=workspace)
            repo = ModelRepository(db, self.namespace)
            totals, in_progress, groups, truncated = repo.usage(
                None if workspace else owner, start, end
            )
            return ModelUsageView(
                by_model=groups,
                groups_truncated=truncated,
                start_at=start,
                end_at=end,
                scope="workspace" if workspace else "own",
                totals=totals,
                in_progress=in_progress,
                budget=daily_budget_summary(db, self.namespace),
            )

    def claim(self, actor: ExternalCommandActor, run_id: UUID) -> ModelExecution:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            principal = self.principal(db, actor)
            owner = principal.user_id
            repo = ModelRepository(db, self.namespace)
            row = repo.run(owner, run_id, lock=True)
            if row is None or row.state != "pending" or row.host_id != self.vault.host_id:
                raise DomainError("CONFLICT", "Model request is no longer waiting to start", 409)
            connection = self.usable(repo.connection(UUID(row.connection_id)), owner)
            if connection.version != row.connection_version:
                raise DomainError(
                    "CONFLICT", "Model connection changed before the request started", 409
                )
            configuration = ModelConnection.model_validate_json(connection.configuration)
            history: list[ModelMessage] = []
            if row.conversation_id is not None:
                conversation = repo.conversation(owner, UUID(row.conversation_id))
                if (
                    conversation is None
                    or conversation.connection_boundary != self.connection_boundary(connection)
                ):
                    raise DomainError(
                        "MODEL_CONVERSATION_CHANGED", "Conversation model changed", 409
                    )
                assert row.turn_index is not None
                parent = self.conversation_parent(repo, owner, UUID(row.conversation_id))
                context = context_history(
                    repo, owner, UUID(row.conversation_id), row.turn_index, parent
                )
                history = list(context.messages)
                row.context_turns, row.context_omitted = context.turns, context.omitted
            credential_id = UUID(connection.credential_id)
            credential = None
            if configuration.protocol != "chatgpt_responses":
                value = self.vault.read(UUID(connection.owner_id), credential_id)
                key = value.get("api_key") if value is not None else None
                if not isinstance(key, str) or not key:
                    raise DomainError(
                        "MODEL_CREDENTIAL_REQUIRED", "Provider credentials are unavailable", 503
                    )
                credential = SecretStr(key)
            row.state = "running"
            return ModelExecution(
                self.run_view(row),
                owner,
                configuration,
                credential,
                credential_id,
                tuple(history),
                principal.timezone,
            )

    def begin_invocation(
        self, actor: ExternalCommandActor, run_id: UUID, ordinal: int, request: ModelRequest
    ) -> UUID:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            repo = ModelRepository(db, self.namespace)
            run = repo.run(owner, run_id, lock=True)
            if run is None or run.state != "running":
                raise DomainError("CONFLICT", "Model request has stopped", 409)
            connection = self.usable(repo.connection(UUID(run.connection_id)), owner)
            if connection.version != run.connection_version:
                raise DomainError("CONFLICT", "Model connection changed during the request", 409)
            config = ModelConnection.model_validate_json(connection.configuration)
            if ordinal == 1:
                require_daily_budget(db, self.namespace, self.clock())
            row = ModelInvocationRow(
                id=str(uuid4()),
                run_id=run.id,
                ordinal=ordinal,
                owner_id=run.owner_id,
                connection_id=connection.id,
                connection_version=connection.version,
                protocol=config.protocol,
                model=config.model,
                role_id=primary_role(
                    ModelRunDetails.model_validate_json(run.result_details).purpose
                ),
                request_fingerprint=fingerprint(request.model_dump_json()),
                state="started",
                started_at=self.clock(),
                usage_report="{}",
                pricing_snapshot=connection.pricing,
            )
            db.add(row)
            db.flush()
            return UUID(row.id)

    def finish_invocation(self, invocation_id: UUID, result: ModelResult) -> None:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            row = ModelRepository(db, self.namespace).invocation(invocation_id)
            if row is None or row.state != "started":
                raise DomainError("CONFLICT", "Model invocation already has an outcome", 409)
            row.state, row.finished_at = result.outcome, self.clock()
            row.input_tokens, row.output_tokens = (
                result.usage.input_tokens,
                result.usage.output_tokens,
            )
            row.usage_report = json.dumps(
                result.usage.reported or {}, ensure_ascii=False, allow_nan=False
            )
            pricing = saved_pricing(row.pricing_snapshot)
            row.cost_usd = pricing.estimate(result.usage) if pricing is not None else None
            row.provider_request_id, row.response_id = (
                result.provider_request_id,
                result.response_id,
            )
            row.error_code = result.error_code

    def record_evidence(
        self,
        actor: ExternalCommandActor,
        run_id: UUID,
        evidence: ModelReadEvidence,
        *,
        expected_owner: UUID,
    ) -> None:
        self.record_evidence_batch(actor, run_id, (evidence,), expected_owner=expected_owner)

    def record_evidence_batch(
        self,
        actor: ExternalCommandActor,
        run_id: UUID,
        evidence: tuple[ModelReadEvidence, ...],
        *,
        expected_owner: UUID,
    ) -> None:
        if not 1 <= len(evidence) <= 8:
            raise ValueError("Read evidence requires one bounded batch")
        batch = tuple(ModelReadEvidence.model_validate(item.model_dump()) for item in evidence)
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            if owner != expected_owner:
                raise DomainError("PERMISSION_DENIED", "Model evidence owner differs", 403)
            row = ModelRepository(db, self.namespace).run(owner, run_id, lock=True)
            if row is None or row.state != "running":
                raise DomainError("CONFLICT", "This model question has stopped", 409)
            details = ModelRunDetails.model_validate_json(row.result_details)
            if any(not allows_tool(details.purpose, item.tool) for item in batch):
                raise DomainError(
                    "TOOL_NOT_ALLOWED", "This conversation cannot use that role's tools", 403
                )
            updated = ModelRunDetails(
                purpose=details.purpose,
                parent=details.parent,
                evidence=(*details.evidence, *batch),
            )
            row.result_details = updated.model_dump_json(exclude_defaults=True)

    def finish_run(
        self,
        actor: ExternalCommandActor,
        run_id: UUID,
        *,
        expected_owner: UUID,
        answer: str = "",
        error_code: str | None = None,
        interrupted: bool = False,
    ) -> None:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            # Finish only the server-captured owner binding, even after revocation.
            principal = self.access.resolve_external_in_transaction(db, actor.subject)
            owner = principal.user_id if principal is not None else None
            row = ModelRepository(db, self.namespace).run(expected_owner, run_id, lock=True)
            if row is None or row.state not in {"pending", "running"}:
                return
            if (row.identity_provider, row.identity_namespace) != (
                self.namespace.provider,
                self.namespace.namespace,
            ):
                raise DomainError("PERMISSION_DENIED", "Model run namespace differs", 403)
            if owner is None or str(owner) != row.owner_id:
                answer, error_code = "", "identity_unavailable"
            if len(answer) > 65536:
                answer, error_code = "", "output_limit"
            row.answer, row.error_code, row.finished_at = answer, error_code, self.clock()
            row.state = "interrupted" if interrupted else "failed" if error_code else "completed"

    def cancel(self, actor: ExternalCommandActor, run_id: UUID) -> ModelRunView:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            owner = self.actor(db, actor)
            row = ModelRepository(db, self.namespace).run(owner, run_id, lock=True)
            if row is None:
                raise DomainError("NOT_FOUND", "Model request was not found", 404)
            if row.state in {"pending", "running"}:
                row.state, row.finished_at = "cancelled", self.clock()
            return self.run_view(row)

    def recover(self) -> int:
        """Call once after taking the exclusive runtime lock; never replay an invocation."""
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            return ModelRepository(db, self.namespace).interrupt_previous_runs(
                self.vault.host_id, self.clock()
            )
