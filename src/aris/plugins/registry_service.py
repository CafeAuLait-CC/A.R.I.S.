"""The host owns persistent lifecycle transactions; manifests receive no database handles."""

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequest, AccessScope, ExternalUserLookup
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_evidence import QUERY_WORKFLOW_TOOLS
from aris.plugins.builtins import WORKFLOW_CAPABILITIES, built_in_manifests
from aris.plugins.handoff_schemas import WorkflowHandoffSource
from aris.plugins.host import ReadWorkflowHost, RunReadWorkflow
from aris.plugins.manifest import ReadWorkflowManifest
from aris.plugins.registry_models import ReadWorkflowHistoryRow, ReadWorkflowRow
from aris.plugins.registry_repo import ReadWorkflowRepository
from aris.plugins.registry_schemas import (
    ChangeReadWorkflowState,
    ReadWorkflowHistory,
    ReadWorkflowManagement,
    RegisteredReadWorkflow,
    RestoreReadWorkflow,
    SaveReadWorkflow,
    WorkflowHistoryEntry,
    WorkflowHistoryQuery,
    WorkflowState,
)
from aris.plugins.trial import TrialReadWorkflow, WorkflowTrialResult
from aris.plugins.validation import CheckReadWorkflow, WorkflowCheckResult, check_workflow

GLOBAL = AccessScope(type="global", id="*")


def inconsistent() -> DomainError:
    return DomainError("PLUGIN_UNAVAILABLE", "Workflow registration is unavailable", 503)


class ReadWorkflowRegistry:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.sessions, self.namespace, self.clock = sessions, namespace, clock
        self.access = AccessService(sessions)
        self.builtins = built_in_manifests()
        self.reserved_ids = frozenset(value.plugin_id for value in self.builtins)

    def administrator(self, db: Session, owner: UUID) -> None:
        target = self.access.external_target_in_transaction(
            db,
            ExternalUserLookup(
                provider=self.namespace.provider, namespace=self.namespace.namespace, user_id=owner
            ),
        )
        if target is None:
            raise DomainError("PERMISSION_DENIED", "Workflow administrator is unavailable", 403)
        self.access.require_in_transaction(
            db, AccessRequest(user_id=owner, permission="identity.manage", scope=GLOBAL)
        )

    def actor(self, db: Session, actor: ExternalCommandActor, *, admin: bool = False) -> UUID:
        if (actor.subject.provider, actor.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ):
            raise DomainError("PERMISSION_DENIED", "Workflow workspace differs", 403)
        principal = self.access.resolve_external_in_transaction(db, actor.subject)
        if principal is None:
            raise DomainError("PERMISSION_DENIED", "Please sign in to continue", 403)
        if admin:
            self.administrator(db, principal.user_id)
        return principal.user_id

    def view(self, row: ReadWorkflowRow) -> RegisteredReadWorkflow:
        try:
            manifest = ReadWorkflowManifest.model_validate_json(row.manifest)
            if (
                row.namespace != self.namespace.namespace
                or row.plugin_id != manifest.plugin_id
                or row.plugin_id in self.reserved_ids
                or manifest.model_dump_json() != row.manifest
                or len(row.manifest.encode()) > 32768
                or set(manifest.permissions) - WORKFLOW_CAPABILITIES
            ):
                raise ValueError("Workflow registration differs")
            return RegisteredReadWorkflow(
                manifest=manifest,
                fingerprint=row.fingerprint,
                revision=row.revision,
                state=cast(WorkflowState, row.state),
                created_at=utc(row.created_at),
                updated_at=utc(row.updated_at),
            )
        except (ValueError, TypeError, RecursionError):
            raise inconsistent() from None

    def management(self, actor: ExternalCommandActor) -> ReadWorkflowManagement:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.actor(db, actor, admin=True)
                rows = ReadWorkflowRepository(db, self.namespace.namespace).catalog()
                if len(rows) > 64:
                    raise inconsistent()
                result = ReadWorkflowManagement(
                    workflows=tuple(self.view(row) for row in rows),
                    approved_capabilities=tuple(sorted(WORKFLOW_CAPABILITIES)),
                    builtins=tuple(value.model_copy(deep=True) for value in self.builtins),
                    read_at=utc(self.clock()),
                )
                self.actor(db, actor, admin=True)
                return result
        except DBAPIError:
            raise inconsistent() from None

    def check_declaration(
        self, actor: ExternalCommandActor, request: CheckReadWorkflow
    ) -> WorkflowCheckResult:
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 3000)
            self.actor(db, actor, admin=True)
            result = check_workflow(request.manifest_json.encode())
            self.actor(db, actor, admin=True)
            return result

    def trial_declaration(
        self,
        actor: ExternalCommandActor,
        request: TrialReadWorkflow,
        runtime: FunctionalReadRuntime,
    ) -> WorkflowTrialResult:
        request = TrialReadWorkflow.model_validate(request.model_dump(mode="json"))

        def guard() -> None:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.actor(db, actor, admin=True)

        guard()
        checked = check_workflow(request.manifest_json.encode())
        if not checked.valid:
            raise DomainError("PLUGIN_INPUT_INVALID", "Check the workflow declaration", 422)
        manifest = ReadWorkflowManifest.model_validate_json(request.manifest_json)
        if set(manifest.permissions) - QUERY_WORKFLOW_TOOLS:
            raise DomainError(
                "PLUGIN_TRIAL_QUERY_ONLY", "Trials accept query-only declarations", 422
            )
        host = ReadWorkflowHost(
            runtime, approved_capabilities=QUERY_WORKFLOW_TOOLS, clock=self.clock
        )
        host.install(manifest, approved_permissions=frozenset(manifest.permissions))
        result = host.execute(
            actor,
            RunReadWorkflow(
                plugin_id=manifest.plugin_id,
                version=manifest.version,
                fingerprint=manifest.fingerprint,
                parameters=request.parameters,
            ),
            current_guard=guard,
        )
        return WorkflowTrialResult(result=result)

    def active(self, actor: ExternalCommandActor) -> tuple[RegisteredReadWorkflow, ...]:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.actor(db, actor)
                rows = ReadWorkflowRepository(db, self.namespace.namespace).catalog(
                    enabled_only=True
                )
                if len(rows) > 30:
                    raise inconsistent()
                result = tuple(self.view(row) for row in rows)
                self.actor(db, actor)
                return result
        except DBAPIError:
            raise inconsistent() from None

    def current(self, actor: ExternalCommandActor, plugin_id: str) -> RegisteredReadWorkflow:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.actor(db, actor)
                row = ReadWorkflowRepository(db, self.namespace.namespace).get(plugin_id)
                if row is None or row.state != "enabled":
                    raise DomainError("PLUGIN_CHANGED", "Workflow is no longer enabled", 409)
                result = self.view(row)
                self.actor(db, actor)
                return result
        except DBAPIError:
            raise inconsistent() from None

    def guard_current(self, actor: ExternalCommandActor, captured: RegisteredReadWorkflow) -> None:
        if self.current(actor, captured.manifest.plugin_id) != captured:
            raise DomainError("PLUGIN_CHANGED", "Workflow changed; reload before running it", 409)

    def require_handoff_manifest(
        self,
        db: Session,
        source: WorkflowHandoffSource,
        *,
        capability: Literal[
            "nova.reminders.create_preview",
            "nova.reservations.create_preview",
            "nova.reminders.cancel_preview",
            "nova.reminders.replace_preview",
        ] = "nova.reminders.create_preview",
    ) -> ReadWorkflowManifest:
        """Hold a custom declaration's row until its host command commits."""
        builtin = next((m for m in self.builtins if m.plugin_id == source.plugin_id), None)
        if builtin is not None:
            manifest, revision = builtin, 0
        else:
            row = ReadWorkflowRepository(db, self.namespace.namespace).get(
                source.plugin_id, lock=True
            )
            if row is None or row.state != "enabled":
                raise DomainError("PLUGIN_CHANGED", "Workflow is no longer enabled", 409)
            current = self.view(row)
            manifest, revision = current.manifest, current.revision
        if (manifest.version, manifest.fingerprint, revision) != (
            source.version,
            source.fingerprint,
            source.revision,
        ):
            raise DomainError(
                "PLUGIN_CHANGED", "Workflow changed; prepare its suggestion again", 409
            )
        step = next((s for s in manifest.steps if s.id == source.task_id), None)
        if step is None or step.capability != capability:
            raise DomainError(
                "PLUGIN_PROPOSAL_INVALID", "This workflow cannot prepare this suggestion", 422
            )
        return manifest

    @staticmethod
    def historical(row: ReadWorkflowHistoryRow) -> RegisteredReadWorkflow:
        try:
            if sha256(row.canonical_result.encode()).hexdigest() != row.result_fingerprint:
                raise ValueError("Workflow history differs")
            result = RegisteredReadWorkflow.model_validate_json(row.canonical_result)
            if (
                result.manifest.plugin_id != row.plugin_id
                or result.revision != row.revision
                or result.updated_at != utc(row.recorded_at)
            ):
                raise ValueError("Workflow history binding differs")
            return result
        except (ValueError, TypeError, RecursionError):
            raise inconsistent() from None

    def history(
        self, actor: ExternalCommandActor, query: WorkflowHistoryQuery
    ) -> ReadWorkflowHistory:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.actor(db, actor, admin=True)
                repo = ReadWorkflowRepository(db, self.namespace.namespace)
                row = repo.get(query.plugin_id)
                if row is None:
                    raise DomainError("NOT_FOUND", "Workflow was not found", 404)
                self.view(row)
                rows = repo.history(query.plugin_id, query.before_revision, query.limit + 1)
                result = ReadWorkflowHistory(
                    entries=tuple(
                        WorkflowHistoryEntry(
                            workflow=self.historical(item),
                            actor_id=item.actor_id,
                            action=cast(Literal["saved", "state_changed"], item.action),
                        )
                        for item in rows[: query.limit]
                    ),
                    next_before_revision=rows[query.limit - 1].revision
                    if len(rows) > query.limit
                    else None,
                )
                self.actor(db, actor, admin=True)
                return result
        except DBAPIError:
            raise inconsistent() from None

    def change(
        self,
        db: Session,
        execution: CommandExecution,
        request: SaveReadWorkflow | ChangeReadWorkflowState | RestoreReadWorkflow,
    ) -> RegisteredReadWorkflow:
        self.administrator(db, execution.actor_id)
        if execution.scope != GLOBAL:
            raise DomainError("PERMISSION_DENIED", "Workflow scope differs", 403)
        request = (
            SaveReadWorkflow.model_validate(request.model_dump(mode="json"))
            if isinstance(request, SaveReadWorkflow)
            else RestoreReadWorkflow.model_validate(request.model_dump(mode="json"))
            if isinstance(request, RestoreReadWorkflow)
            else ChangeReadWorkflowState.model_validate(request.model_dump(mode="json"))
        )
        saving = isinstance(request, SaveReadWorkflow | RestoreReadWorkflow)
        operation = "saved" if saving else "state_changed"
        operation_key = "restored" if isinstance(request, RestoreReadWorkflow) else operation
        request_fp = sha256(
            (operation_key + "\x00" + request.model_dump_json()).encode()
        ).hexdigest()
        repo = ReadWorkflowRepository(db, self.namespace.namespace)
        repo.lock_registry()
        self.administrator(db, execution.actor_id)
        previous = repo.operation(execution.command_id)
        if previous is not None:
            if (previous.namespace, previous.actor_id, previous.request_fingerprint) != (
                self.namespace.namespace,
                str(execution.actor_id),
                request_fp,
            ):
                raise DomainError("CONFLICT", "Workflow operation differs", 409)
            return self.historical(previous)
        manifest = request.manifest if isinstance(request, SaveReadWorkflow) else None
        plugin_id = (
            manifest.plugin_id
            if manifest is not None
            else cast(ChangeReadWorkflowState | RestoreReadWorkflow, request).plugin_id
        )
        if plugin_id in self.reserved_ids:
            raise DomainError("PERMISSION_DENIED", "Built-in workflows cannot be replaced", 403)
        row = repo.get(plugin_id, lock=True)
        old = self.view(row) if row is not None else None
        if request.expected_revision != (old.revision if old else 0):
            raise DomainError("PLUGIN_CHANGED", "Workflow changed; reload before saving", 409)
        if isinstance(request, RestoreReadWorkflow):
            source = repo.revision(plugin_id, request.source_revision)
            if source is None:
                raise DomainError(
                    "PLUGIN_CHANGED", "Workflow history is unavailable; reload it", 409
                )
            historical = self.historical(source)
            if historical.fingerprint != request.source_fingerprint:
                raise DomainError("PLUGIN_CHANGED", "Workflow history differs; reload it", 409)
            restored = historical.manifest.model_copy(update={"version": request.version})
            try:
                manifest = SaveReadWorkflow(
                    manifest_json=restored.model_dump_json(),
                    expected_revision=request.expected_revision,
                    approved_permissions=request.approved_permissions,
                    enabled=request.enabled,
                ).manifest
            except ValueError:
                raise DomainError(
                    "VALIDATION_ERROR", "Approve exactly the historical capabilities", 422
                ) from None
        now = utc(self.clock())
        if old is not None and now < old.updated_at:
            raise inconsistent()
        if isinstance(request, SaveReadWorkflow | RestoreReadWorkflow):
            assert manifest is not None
            if set(request.approved_permissions) - WORKFLOW_CAPABILITIES:
                raise DomainError(
                    "PLUGIN_PERMISSION_NOT_APPROVED",
                    "This capability is not supported by the read host",
                    403,
                )
            if (
                old is not None
                and manifest.fingerprint != old.fingerprint
                and tuple(map(int, manifest.version.split(".")))
                <= tuple(map(int, old.manifest.version.split(".")))
            ):
                raise DomainError(
                    "PLUGIN_CHANGED",
                    "Increase the manifest version before changing its content",
                    409,
                )
            state: WorkflowState = "enabled" if request.enabled else "disabled"
        else:
            if old is None:
                raise DomainError("NOT_FOUND", "Workflow was not found", 404)
            state = request.state
            if old.state == "removed" and state != "removed":
                raise DomainError(
                    "PLUGIN_CHANGED", "Review the manifest before installing it again", 409
                )
        if (
            state == "enabled"
            and (old is None or old.state != "enabled")
            and repo.count(enabled_only=True) >= 30
        ):
            raise DomainError("PLUGIN_LIMIT", "Thirty custom workflows are already enabled", 409)
        if row is None:
            assert manifest is not None
            if repo.count() >= 64:
                raise DomainError(
                    "PLUGIN_LIMIT", "Workflow registry has reached its saved-entry limit", 409
                )
            row = ReadWorkflowRow(
                namespace=self.namespace.namespace, plugin_id=plugin_id, created_at=now
            )
            repo.add(row)
        if manifest is not None:
            row.manifest, row.fingerprint = manifest.model_dump_json(), manifest.fingerprint
        row.state, row.revision, row.updated_at = state, (old.revision + 1 if old else 1), now
        result = self.view(row)
        db.flush()
        body = result.model_dump_json()
        if len(body.encode()) > 65536:
            raise inconsistent()
        repo.add(
            ReadWorkflowHistoryRow(
                command_id=str(execution.command_id),
                namespace=self.namespace.namespace,
                plugin_id=plugin_id,
                revision=result.revision,
                actor_id=str(execution.actor_id),
                action=operation,
                request_fingerprint=request_fp,
                result_fingerprint=sha256(body.encode()).hexdigest(),
                canonical_result=body,
                recorded_at=now,
            )
        )
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action="plugin.read_workflow_" + operation,
                target=plugin_id,
                request_id=execution.request_id,
                recorded_at=now,
                changes={
                    "namespace": self.namespace.namespace,
                    "revision": result.revision,
                    "state": result.state,
                    "manifest_fingerprint": result.fingerprint,
                    "approved_capabilities": list(result.manifest.permissions),
                    **(
                        {
                            "restored_from_revision": request.source_revision,
                            "restored_from_fingerprint": request.source_fingerprint,
                        }
                        if isinstance(request, RestoreReadWorkflow)
                        else {}
                    ),
                },
            )
        )
        return result
