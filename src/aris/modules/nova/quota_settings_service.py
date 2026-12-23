"""Current rules and one atomic administrator-confirmed settings change."""

import os
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, UserPrincipal
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.nova.availability_schemas import BasicReservationRules
from aris.modules.nova.policy_catalog_repo import PolicyCatalogRepository
from aris.modules.nova.policy_catalog_schemas import RecordPolicyDraft
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE, PolicyCatalogService
from aris.modules.nova.policy_enforcement_repo import PolicyEnforcementRepository
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementRuntime
from aris.modules.nova.policy_enforcement_support import (
    require_enforcement_source,
    validate_enforcement_runtime,
)
from aris.modules.nova.policy_schemas import (
    GpuAllocationPolicy,
    IdleReclaim,
    IdleReclaimRules,
    NodeQuotaRules,
)
from aris.modules.nova.policy_source import CompiledPolicy, compile_policy
from aris.modules.nova.quota_settings_repo import (
    ActiveQuotaRepository,
    ActiveQuotaSelection,
    QuotaSettingsRepository,
)
from aris.modules.nova.quota_settings_schemas import (
    QuotaSettingsHistory,
    QuotaSettingsHistoryItem,
    QuotaSettingsHistoryQuery,
    QuotaSettingsPreview,
    QuotaSettingsSnapshot,
    QuotaSettingsValues,
    StoredQuotaSettings,
    UpdateQuotaSettings,
)


def _effective_idle(
    selected: ActiveQuotaSelection, source: GpuAllocationPolicy, now: datetime
) -> tuple[datetime, IdleReclaim]:
    rule = source.spec.idle_reclaim
    # The opt-in deployment default binds to exactly one existing selection.
    # A confirmed edit (even just disabling it) always supersedes that ID.
    if rule.mode == "disabled" and os.getenv("ARIS_IDLE_INITIAL_SELECTION") == str(selected.id):
        try:
            start = datetime.fromisoformat(os.environ["ARIS_IDLE_INITIAL_FROM"])
            if start.tzinfo is None or not selected.published_at <= start <= now:
                raise ValueError
        except (KeyError, ValueError):
            raise DomainError("QUOTA_NOT_READY", "Idle policy start is unavailable", 503) from None
        return start.astimezone(UTC), IdleReclaimRules(
            mode="enabled",
            utilization_below_percent=1,
            observation_seconds=900,
            grace_seconds=600,
            action="release_reservation",
        )
    return selected.published_at, rule


def idle_reclaim_in_transaction(
    db: Session, runtime: PolicyEnforcementRuntime, now: datetime
) -> tuple[UUID, datetime, IdleReclaimRules] | None:
    """Pin the exact current selection until the caller's transaction ends."""
    runtime = validate_enforcement_runtime(runtime)
    repo = ActiveQuotaRepository(db)
    namespace = runtime.namespace.namespace
    repo.lock_channel(namespace, runtime.name, shared=True)
    selected = repo.current(namespace, runtime.name)
    if selected is None or not selected.request.enabled:
        return None
    source = selected.request.source
    if source is None or selected.requirements.runtime != runtime or selected.published_at > now:
        raise DomainError("QUOTA_NOT_READY", "Active policy runtime is unavailable", 503)
    record = PolicyCatalogRepository(db).exact(source)
    if record is None:
        raise DomainError("QUOTA_NOT_READY", "Active policy source is unavailable", 503)
    stored = PolicyCatalogService._view(record)
    if (
        stored.id != selected.source_id
        or stored.fingerprint != selected.request.expected_source_fingerprint
    ):
        raise DomainError("QUOTA_NOT_READY", "Active policy source identity differs", 503)
    require_enforcement_source(compile_policy(stored.source), runtime)
    start, rule = _effective_idle(selected, stored.source, now)
    if rule.mode == "disabled":
        return None
    return selected.id, start, rule


class QuotaSettingsService:
    def __init__(
        self,
        catalog: PolicyCatalogService,
        runtime: PolicyEnforcementRuntime,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.catalog, self.sessions = catalog, catalog.sessions
        self.runtime = validate_enforcement_runtime(runtime)
        self.clock = clock or (lambda: datetime.now(UTC))

    def _authorize(self, db: Session, actor: ActorContext, *, write: bool = False) -> None:
        self.catalog._authorize(db, actor)
        if write:
            self.catalog.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=actor.actor_id, permission="policy.publish", scope=GLOBAL_SCOPE
                ),
            )
        if isinstance(actor, CommandExecution) and (
            actor.execution_deadline is not None and self.clock() >= actor.execution_deadline
        ):
            raise DomainError("EXECUTION_EXPIRED", "Quota settings command deadline passed", 409)

    def _selected(
        self, db: Session, actor: ActorContext, name: str
    ) -> tuple[ActiveQuotaSelection, CompiledPolicy]:
        self._authorize(db, actor)
        if name != self.runtime.name:
            raise DomainError("PERMISSION_DENIED", "Quota policy is outside this workspace", 403)
        selected = ActiveQuotaRepository(db).current(self.runtime.namespace.namespace, name)
        if selected is None or not selected.request.enabled:
            raise DomainError("POLICY_NOT_READY", "An active quota policy is required", 503)
        source = selected.request.source
        if source is None or selected.request.expected_source_fingerprint is None:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Current quota source is unavailable", 503)
        stored = self.catalog.exact_in_transaction(db, actor, source)
        if (
            stored.id != selected.source_id
            or stored.fingerprint != selected.request.expected_source_fingerprint
            or selected.published_at > self.clock()
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Current quota source differs", 503)
        compiled = compile_policy(stored.source)
        require_enforcement_source(compiled, self.runtime)
        return selected, compiled

    @staticmethod
    def values(source: GpuAllocationPolicy) -> QuotaSettingsValues:
        quota = source.spec.quota
        if not isinstance(quota, NodeQuotaRules):
            raise DomainError("POLICY_NOT_SUPPORTED", "Per-node quota settings are required", 409)
        return QuotaSettingsValues(
            limits=tuple(sorted(quota.node_limits, key=lambda row: row.node_id)),
            reservation=source.spec.reservation,
            idle_reclaim=source.spec.idle_reclaim,
        )

    def _new_source(
        self, source: GpuAllocationPolicy, request: UpdateQuotaSettings
    ) -> CompiledPolicy:
        quota = source.spec.quota
        assert isinstance(quota, NodeQuotaRules)
        if {row.node_id for row in request.values.limits} != {
            row.node_id for row in quota.node_limits
        }:
            raise DomainError(
                "VALIDATION_ERROR", "Quota settings must contain every current node", 422
            )
        BasicReservationRules(**request.values.reservation.model_dump())
        limits = {row.node_id: row.limit for row in request.values.limits}
        spec = source.spec.model_dump(mode="json")
        spec["quota"] = {
            **quota.model_dump(mode="json"),
            "node_limits": [
                {"node_id": row.node_id, "limit": limits[row.node_id].model_dump(mode="json")}
                for row in quota.node_limits
            ],
        }
        spec["reservation"] = request.values.reservation.model_dump(mode="json")
        if request.values.idle_reclaim is not None:
            spec["idle_reclaim"] = request.values.idle_reclaim.model_dump(mode="json")
        changed = GpuAllocationPolicy.model_validate(
            {
                **source.model_dump(mode="json"),
                "metadata": {"name": request.name, "version": request.expected_catalog_version + 1},
                "spec": spec,
            }
        )
        compiled = compile_policy(changed)
        require_enforcement_source(compiled, self.runtime)
        return compiled

    def read(self, actor: ActorContext, name: str) -> QuotaSettingsSnapshot:
        try:
            with self.sessions() as db, db.no_autoflush:
                transaction_budget(db, 100, 1500, 4000)
                selected, compiled = self._selected(db, actor, name)
                can_edit = True
                try:
                    self._authorize(db, actor, write=True)
                except DomainError as error:
                    if error.code != "PERMISSION_DENIED":
                        raise
                    can_edit = False
                idle_start, idle = _effective_idle(selected, compiled.source, self.clock())
                result = QuotaSettingsSnapshot(
                    name=name,
                    current=selected.reference,
                    source=compiled.source,
                    effective_idle_reclaim=idle,
                    runtime_fingerprint=self.runtime.fingerprint,
                    latest_catalog_version=PolicyCatalogRepository(db).latest_version(name),
                    changed_at=idle_start,
                    can_edit=can_edit,
                    needs_runtime_update=selected.requirements.runtime != self.runtime,
                )
                self._authorize(db, actor)
                return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Quota settings are unavailable", 503
            ) from None

    def _preview(
        self, db: Session, actor: ActorContext, request: UpdateQuotaSettings
    ) -> tuple[QuotaSettingsPreview, ActiveQuotaSelection, CompiledPolicy]:
        self._authorize(db, actor, write=True)
        selected, compiled = self._selected(db, actor, request.name)
        if (
            selected.reference != request.expected_current
            or request.expected_runtime_fingerprint != self.runtime.fingerprint
            or PolicyCatalogRepository(db).latest_version(request.name)
            != request.expected_catalog_version
        ):
            raise DomainError("CONFLICT", "Quota rules changed; reload before saving", 409)
        _, idle = _effective_idle(selected, compiled.source, self.clock())
        if request.values.idle_reclaim is None and idle.mode == "enabled":
            raise DomainError("CONFLICT", "Review the active idle rule before saving", 409)
        changed = self._new_source(compiled.source, request)
        before = self.values(compiled.source).model_copy(update={"idle_reclaim": idle})
        preview = QuotaSettingsPreview(
            request=request,
            before=before,
            changed=before != self.values(changed.source)
            or selected.requirements.runtime != self.runtime,
            new_source_version=changed.source.metadata.version,
        )
        self._authorize(db, actor, write=True)
        return preview, selected, changed

    def preview(self, actor: ActorContext, request: UpdateQuotaSettings) -> QuotaSettingsPreview:
        request = UpdateQuotaSettings.model_validate(request.model_dump(mode="json"))
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1500, 4000)
                return self._preview(db, actor, request)[0]
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Quota preview is unavailable", 503
            ) from None

    def update_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: UpdateQuotaSettings,
    ) -> dict[str, JsonValue]:
        try:
            return self._update_in_transaction(db, execution, principal, request)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Quota settings could not be saved; retry shortly", 503
            ) from None

    def _update_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: UpdateQuotaSettings,
    ) -> dict[str, JsonValue]:
        if execution.actor_id != principal.user_id or execution.scope != GLOBAL_SCOPE:
            raise DomainError("PERMISSION_DENIED", "Quota settings actor or scope differs", 403)
        request = UpdateQuotaSettings.model_validate(request.model_dump(mode="json"))
        transaction_budget(db, 100, 1500, 6000)
        with transaction_savepoint(db):
            self._authorize(db, execution, write=True)
            repo = QuotaSettingsRepository(db)
            existing = repo.command(execution.command_id)
            if existing is not None:
                if existing.change != request or existing.published_by != execution.actor_id:
                    raise DomainError("CONFLICT", "Quota command differs from its original", 409)
                return self._receipt(existing, created=False)
            active = ActiveQuotaRepository(db)
            active.lock_channel(self.runtime.namespace.namespace, request.name)
            self._authorize(db, execution, write=True)
            preview, selected, compiled = self._preview(db, execution, request)
            if not preview.changed:
                return {"changed": False, "created": False, "mode": "enforced"}
            saved_source = self.catalog.record_in_transaction(
                db,
                execution,
                principal,
                RecordPolicyDraft(
                    source=compiled.source,
                    reason="Administrator confirmed the current quota settings in one operation.",
                ),
            )
            if not saved_source.created:
                raise DomainError("CONFLICT", "Quota source version was concurrently created", 409)
            draft = StoredQuotaSettings.model_construct(
                id=uuid5(
                    NAMESPACE_URL, "aris.nova.direct_quota_settings:" + str(execution.command_id)
                ),
                namespace=self.runtime.namespace,
                revision=selected.revision + 1,
                change=request,
                source=saved_source.reference,
                source_id=saved_source.id,
                source_fingerprint=saved_source.fingerprint,
                runtime=self.runtime,
                legacy_anchor=selected.legacy_anchor
                if isinstance(selected, StoredQuotaSettings)
                else selected.reference,
                previous_settings_id=selected.id
                if isinstance(selected, StoredQuotaSettings)
                else None,
                published_by=principal.user_id,
                command_id=execution.command_id,
                request_id=execution.request_id,
                published_at=self.clock(),
                fingerprint="0" * 64,
            )
            value = StoredQuotaSettings.model_validate(
                {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
            )
            self._authorize(db, execution, write=True)
            if not repo.insert(value):
                raise DomainError("CONFLICT", "Quota settings were concurrently recorded", 409)
            self._event(db, execution, value)
            db.flush()
            self._authorize(db, execution, write=True)
            if active.current(self.runtime.namespace.namespace, request.name) != value:
                raise DomainError("CONFLICT", "Quota settings changed while saving", 409)
            return self._receipt(value, created=True)

    @staticmethod
    def _receipt(value: StoredQuotaSettings, *, created: bool) -> dict[str, JsonValue]:
        return {
            "id": str(value.id),
            "fingerprint": value.fingerprint,
            "revision": value.revision,
            "mode": "enforced",
            "changed": True,
            "created": created,
        }

    @staticmethod
    def _event(db: Session, execution: CommandExecution, value: StoredQuotaSettings) -> None:
        now = value.published_at
        event_id = str(uuid4())
        db.add(
            DomainEvent(
                event_id=event_id,
                event_type="policy.quota_settings_updated",
                event_version=1,
                aggregate_type="quota_policy_settings",
                aggregate_id=str(value.id),
                aggregate_version=value.revision,
                occurred_at=now,
                recorded_at=now,
                actor=str(execution.actor_id),
                correlation_id=execution.request_id,
                causation_id=str(execution.command_id),
                payload={
                    "settings_id": str(value.id),
                    "source_id": str(value.source_id),
                    "fingerprint": value.fingerprint,
                    "authorization": "confirmed_administrator",
                },
            )
        )
        db.flush()
        db.add(OutboxEntry(event_id=event_id, created_at=now))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action="policy.quota_settings_updated",
                target=str(value.id),
                request_id=execution.request_id,
                recorded_at=now,
                changes={
                    "command_id": str(execution.command_id),
                    "fingerprint": value.fingerprint,
                    "source_id": str(value.source_id),
                    "authorization": "confirmed_administrator",
                    "previous_id": str(value.change.expected_current.id),
                },
            )
        )

    def history(
        self, actor: ActorContext, query: QuotaSettingsHistoryQuery
    ) -> QuotaSettingsHistory:
        with self.sessions() as db, db.no_autoflush:
            transaction_budget(db, 100, 1500, 4000)
            self._authorize(db, actor, write=True)
            if query.name != self.runtime.name:
                raise DomainError(
                    "PERMISSION_DENIED", "Quota policy is outside this workspace", 403
                )
            namespace = self.runtime.namespace.namespace
            direct = QuotaSettingsRepository(db).page(
                namespace, query.name, query.before_revision, query.limit
            )
            legacy = PolicyEnforcementRepository(db).page(
                namespace, query.name, query.before_revision, query.limit
            )
            combined: list[ActiveQuotaSelection] = [*direct, *legacy]
            rows = sorted(combined, key=lambda row: row.revision, reverse=True)
            selected = rows[: query.limit]
            result = QuotaSettingsHistory(
                items=tuple(
                    QuotaSettingsHistoryItem(
                        reference=row.reference,
                        revision=row.revision,
                        published_at=row.published_at,
                        enabled=row.request.enabled,
                        action="settings_saved"
                        if isinstance(row, StoredQuotaSettings)
                        else "legacy_selection",
                    )
                    for row in selected
                ),
                next_before_revision=selected[-1].revision if len(rows) > query.limit else None,
            )
            self._authorize(db, actor, write=True)
            return result
