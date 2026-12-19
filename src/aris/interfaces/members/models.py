"""Authenticated model workspace under the existing browser transport and CSRF boundary."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, TypeAdapter, ValidationError

from aris.core.access.sessions import LoginSessionService
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.conversation_purpose import ConversationPurpose
from aris.intelligence.dialogue_lifecycle import CloseModelConversation
from aris.intelligence.model_catalog import ModelCatalogService
from aris.intelligence.model_catalog_schemas import ReadModelCatalog
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_workspace_schemas import (
    AskModel,
    ModelConversationView,
    ModelRunView,
    ModelUsageView,
    RenameModelConversation,
    SaveModelConnection,
    SavePersonalChatGPT,
)
from aris.intelligence.oidc import OAuthUnavailable
from aris.intelligence.workspace_budget_schemas import SaveWorkspaceDailyBudget
from aris.interfaces.members.model_proposals import recheck_proposal
from aris.interfaces.members.model_reminder_proposals import recheck_reminder
from aris.interfaces.members.model_rendering import render_conversation, render_model_run
from aris.interfaces.members.model_usage_export import usage_csv

MODEL_MEDIA_TYPE = "application/vnd.aris.models+json"


class ReadConnections(ModelContract):
    action: Literal["connections"]


class SaveConnection(ModelContract):
    action: Literal["save_connection"]
    request: SaveModelConnection


class ReadConnectionCatalog(ModelContract):
    action: Literal["connection_catalog"]
    request: ReadModelCatalog


class ReadDailyBudget(ModelContract):
    action: Literal["daily_budget"]


class SaveDailyBudget(ModelContract):
    action: Literal["save_daily_budget"]
    request: SaveWorkspaceDailyBudget


class ReadModelUsage(ModelContract):
    action: Literal["usage", "usage_export"]
    scope: Literal["own", "workspace"] = "own"
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None


class Ask(ModelContract):
    action: Literal["ask"]
    request: AskModel


class ReadRun(ModelContract):
    action: Literal["run", "cancel"]
    run_id: UUID


class ReadConversations(ModelContract):
    action: Literal["conversations"]
    before: AwareDatetime | None = None
    before_id: UUID | None = None
    updated_from: AwareDatetime | None = None
    updated_until: AwareDatetime | None = None
    search: str = Field(default="", max_length=80, repr=False)
    include_prompts: bool = Field(default=False, strict=True)
    purpose: ConversationPurpose | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RenameConversation(ModelContract):
    action: Literal["rename_conversation"]
    request: RenameModelConversation


class CloseConversation(ModelContract):
    action: Literal["close_conversation"]
    request: CloseModelConversation


class ReadConversation(ModelContract):
    action: Literal["conversation"]
    conversation_id: UUID
    before_turn: int | None = Field(default=None, ge=1, le=2001, strict=True)


class ReadConversationUsage(ModelContract):
    action: Literal["conversation_usage"]
    conversation_id: UUID


class ReadReservationSuggestion(ModelContract):
    action: Literal["reservation_suggestion"]
    run_id: UUID
    evidence_id: UUID


class ReadReminderSuggestion(ModelContract):
    action: Literal["reminder_suggestion"]
    run_id: UUID
    evidence_id: UUID


class ChatGPTAction(ModelContract):
    action: Literal["chatgpt_status", "chatgpt_catalog", "chatgpt_disconnect"]


class ChatGPTStart(ModelContract):
    action: Literal["chatgpt_start"]
    local_browser: Literal[True]


class ChatGPTCancel(ModelContract):
    action: Literal["chatgpt_cancel"]
    flow_id: UUID


class ChatGPTSelect(ModelContract):
    action: Literal["chatgpt_select"]
    request: SavePersonalChatGPT


type ModelInput = Annotated[
    ReadConnections
    | SaveConnection
    | ReadConnectionCatalog
    | ReadDailyBudget
    | SaveDailyBudget
    | ReadModelUsage
    | Ask
    | ReadRun
    | ReadConversations
    | CloseConversation
    | ReadConversation
    | ReadConversationUsage
    | RenameConversation
    | ReadReservationSuggestion
    | ReadReminderSuggestion
    | ChatGPTAction
    | ChatGPTStart
    | ChatGPTCancel
    | ChatGPTSelect,
    Field(discriminator="action"),
]
MODEL_INPUT: TypeAdapter[ModelInput] = TypeAdapter(ModelInput)


class ModelPortal:
    def __init__(
        self,
        login: LoginSessionService,
        service: ModelWorkspaceService,
        executor: ModelExecutor,
        *,
        catalogs: ModelCatalogService | None = None,
    ) -> None:
        if (
            login.sessions is not service.sessions
            or login.namespace != service.namespace
            or executor.service is not service
            or (catalogs is not None and catalogs.workspace is not service)
        ):
            raise ValueError("Model workspace must share this portal identity and database")
        self.login, self.service, self.executor = login, service, executor
        self.catalogs = catalogs or ModelCatalogService(service)

    async def close(self) -> None:
        local = self.service.chatgpt
        if local is not None:
            await asyncio.to_thread(local.close)
        await self.executor.close()
        if local is not None:
            await asyncio.to_thread(local.oauth.client.close)

    async def operate(
        self, token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> ModelContract:
        try:
            query = MODEL_INPUT.validate_python(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Invalid model workspace request", 422) from None
        current = await asyncio.to_thread(self.login.current, token)
        actor = ExternalCommandActor(subject=current.subject, request_id=request_id)
        launch = None
        result: ModelContract
        if isinstance(query, ReadConnections):
            result = await asyncio.to_thread(self.service.workspace, actor)
        elif isinstance(query, SaveConnection):
            result = await asyncio.to_thread(self.service.save_connection, actor, query.request)
        elif isinstance(query, ReadConnectionCatalog):
            result = await self.catalogs.read(actor, query.request)
        elif isinstance(query, ReadDailyBudget):
            result = await asyncio.to_thread(self.service.daily_budget, actor)
        elif isinstance(query, SaveDailyBudget):
            result = await asyncio.to_thread(self.service.save_daily_budget, actor, query.request)
        elif isinstance(query, ReadModelUsage):
            result = await asyncio.to_thread(
                self.service.usage,
                actor,
                query.start_at or datetime(1970, 1, 1, tzinfo=UTC),
                query.end_at or self.service.clock(),
                workspace=query.scope == "workspace",
            )
        elif isinstance(query, (ChatGPTAction, ChatGPTStart, ChatGPTCancel, ChatGPTSelect)):
            owner = await asyncio.to_thread(self.service.current_owner, actor)
            connection = self.service.personal_chatgpt_id(owner)
            local = self.service.require_chatgpt()

            def verify() -> None:
                latest = self.login.current(token)
                if latest.subject != current.subject or latest.principal.user_id != owner:
                    raise DomainError("PERMISSION_DENIED", "Member login changed", 403)

            try:
                if isinstance(query, ChatGPTStart):
                    result = await asyncio.to_thread(local.start, owner, connection, verify)
                elif isinstance(query, ChatGPTCancel):
                    result = await asyncio.to_thread(local.cancel, owner, query.flow_id)
                elif isinstance(query, ChatGPTSelect):
                    result = await asyncio.to_thread(
                        self.service.save_chatgpt, actor, query.request
                    )
                elif query.action == "chatgpt_catalog":
                    result = await asyncio.to_thread(local.catalog, owner, connection)
                elif query.action == "chatgpt_disconnect":
                    active = (await asyncio.to_thread(self.service.workspace, actor)).active_run
                    if active is not None and active.connection_id == connection:
                        await self.executor.cancel(actor, active.id)
                    result = await asyncio.to_thread(self.service.disconnect_chatgpt, actor)
                else:
                    result = await asyncio.to_thread(local.view, owner, connection)
            except OAuthUnavailable:
                raise DomainError(
                    "MODEL_OAUTH_REQUIRED",
                    "ChatGPT connection is unavailable; connect again or retry",
                    503,
                ) from None
        elif isinstance(query, Ask):
            run, created = await asyncio.to_thread(self.service.submit, actor, query.request)
            result = run
            if created:
                launch = run.id
        elif isinstance(query, ReadConversations):
            result = await asyncio.to_thread(
                self.service.conversations,
                actor,
                before=query.before,
                before_id=query.before_id,
                updated_from=query.updated_from,
                updated_until=query.updated_until,
                search=query.search,
                include_prompts=query.include_prompts,
                purpose=query.purpose,
            )
        elif isinstance(query, RenameConversation):
            result = await asyncio.to_thread(self.service.rename_conversation, actor, query.request)
        elif isinstance(query, CloseConversation):
            result = await asyncio.to_thread(self.service.close_conversation, actor, query.request)
        elif isinstance(query, ReadConversationUsage):
            result = await asyncio.to_thread(
                self.service.conversation_usage, actor, query.conversation_id
            )
        elif isinstance(query, ReadConversation):
            result = await asyncio.to_thread(
                self.service.read_conversation,
                actor,
                query.conversation_id,
                before_turn=query.before_turn,
            )
        elif isinstance(query, ReadReservationSuggestion | ReadReminderSuggestion):
            run = await asyncio.to_thread(self.service.read_run, actor, query.run_id)
            result = await asyncio.to_thread(
                recheck_reminder if isinstance(query, ReadReminderSuggestion) else recheck_proposal,
                run,
                query.evidence_id,
                actor,
                self.executor.tools,
                self.service.clock,
            )
        else:
            if query.action == "cancel":
                await self.executor.cancel(actor, query.run_id)
            result = await asyncio.to_thread(self.service.read_run, actor, query.run_id)
        try:
            after = await asyncio.to_thread(self.login.current, token)
        except DomainError:
            if launch is not None:
                await asyncio.to_thread(
                    self.service.finish_run,
                    actor,
                    launch,
                    expected_owner=current.principal.user_id,
                    error_code="login_changed",
                )
            raise
        if after.subject != current.subject or after.principal.user_id != current.principal.user_id:
            if launch is not None:
                await asyncio.to_thread(self.service.cancel, actor, launch)
            raise DomainError("PERMISSION_DENIED", "Member login changed", 403)
        if launch is not None:
            try:
                self.executor.launch(actor, current.principal.user_id, launch)
            except DomainError:
                await asyncio.to_thread(self.service.cancel, actor, launch)
                raise
        if isinstance(query, ReadModelUsage) and query.action == "usage_export":
            assert isinstance(result, ModelUsageView)
            return usage_csv(result, self.service.clock())
        if isinstance(result, ModelConversationView):
            return render_conversation(result)
        return render_model_run(result) if isinstance(result, ModelRunView) else result
