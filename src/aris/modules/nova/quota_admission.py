"""Formal quota is conjunctive with, never a substitute for, reservation checks."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from aris.core.access.service import AccessService
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.current_period_schemas import CurrentPeriodCoverageRequest
from aris.modules.lyra.quota_capture_schemas import CapturedQuotaInputs
from aris.modules.lyra.quota_capture_service import CurrentQuotaCaptureService
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.nova.availability_schemas import AvailabilityQuery, BasicReservationRules
from aris.modules.nova.current_policy_usage import CurrentUsageNode
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.policy_catalog_repo import PolicyCatalogRepository
from aris.modules.nova.policy_catalog_service import PolicyCatalogService
from aris.modules.nova.policy_enforcement_repo import PolicyEnforcementRepository
from aris.modules.nova.policy_enforcement_schemas import (
    PolicyEnforcementRuntime,
    StoredPolicyEnforcement,
)
from aris.modules.nova.policy_enforcement_support import (
    require_enforcement_source,
    validate_enforcement_runtime,
)
from aris.modules.nova.policy_role_context import (
    PolicyRoleContext,
    resolve_limits,
    role_query,
    select_role_context,
)
from aris.modules.nova.policy_schemas import (
    LimitedQuota,
    NodeQuotaRules,
    QuotaLimit,
    UnlimitedQuota,
)
from aris.modules.nova.policy_source import CompiledPolicy, compile_policy
from aris.modules.nova.policy_units import PolicyTimeWindow, policy_quota_window
from aris.modules.nova.quota_admission_schemas import (
    FormalQuotaAdmissionEvidence,
    QuotaAdmissionEvidence,
    UnlimitedQuotaAdmissionEvidence,
)
from aris.modules.nova.quota_history_service import exact_seconds
from aris.modules.nova.recorded_quota_balance import fraction, recorded_quota_balance
from aris.modules.vega.target_schemas import NodeGpuInventoryQuery
from aris.modules.vega.target_service import VegaTargetService


@dataclass(frozen=True)
class _QuotaAdmission:
    actor: ActorContext
    query: AvailabilityQuery
    node_id: str
    selection: StoredPolicyEnforcement
    method: CurrentUsageNode
    compiled: CompiledPolicy
    period: PolicyTimeWindow
    limit: QuotaLimit
    captured_until: datetime
    captured: CapturedQuotaInputs | None
    minimum: Fraction
    upper: Fraction
    rules: BasicReservationRules
    role_context: PolicyRoleContext | None


class FormalQuotaAdmissionService:
    def __init__(
        self,
        runtime: PolicyEnforcementRuntime,
        captures: CurrentQuotaCaptureService,
        targets: VegaTargetService,
        *,
        roles: AccessService,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.runtime = validate_enforcement_runtime(runtime)
        self.captures, self.targets = captures, targets
        self.roles = roles
        self.clock = clock or (lambda: datetime.now(UTC))
        if {
            node.coverage_schedule.configuration.fingerprint
            for node in self.runtime.nodes
            if node.coverage_schedule is not None
        } != {cfg.fingerprint for cfg in captures.configurations}:
            raise ValueError("Formal runtime differs from the public quota reader sources")

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Formal quota requires a zoned clock")
        return now.astimezone(UTC)

    def _current(self, db: Session) -> StoredPolicyEnforcement | None:
        repo = PolicyEnforcementRepository(db)
        repo.lock_channel(self.runtime.namespace.namespace, self.runtime.name, shared=True)
        selection = repo.current(self.runtime.namespace.namespace, self.runtime.name)
        if selection is None or not selection.request.enabled:
            return None
        if selection.requirements.runtime.fingerprint != self.runtime.fingerprint:
            raise DomainError(
                "QUOTA_NOT_READY",
                "Active policy runtime differs; retry after configuration is updated",
                503,
            )
        return selection

    def _inventory(self, db: Session, node: CurrentUsageNode, query: AvailabilityQuery) -> str:
        schedule = node.coverage_schedule
        if schedule is None:
            raise DomainError("QUOTA_NOT_READY", "Quota node sources are unavailable", 503)
        inventory = self.targets.node_inventory_in_transaction(
            db, NodeGpuInventoryQuery(node_id=node.node_id)
        )
        if (
            inventory is None
            or query.gpu_uuid not in inventory.gpu_uuids
            or not set(inventory.gpu_uuids) <= set(schedule.configuration.gpu_uuids)
        ):
            raise DomainError("QUOTA_NOT_READY", "Quota GPU inventory requires configuration", 503)
        return inventory.fingerprint

    def _source(self, db: Session, selection: StoredPolicyEnforcement) -> CompiledPolicy:
        source = selection.request.source
        record = PolicyCatalogRepository(db).exact(source) if source is not None else None
        if record is None:
            raise DomainError("QUOTA_NOT_READY", "Active policy source is unavailable", 503)
        stored = PolicyCatalogService._view(record)
        if (
            stored.id != selection.source_id
            or stored.fingerprint != selection.request.expected_source_fingerprint
        ):
            raise DomainError("QUOTA_NOT_READY", "Active policy source identity differs", 503)
        compiled = compile_policy(stored.source)
        require_enforcement_source(compiled, self.runtime)
        if self._now() < selection.published_at:
            raise DomainError("QUOTA_NOT_READY", "Formal policy is not yet effective", 503)
        return compiled

    def _roles(
        self, db: Session, compiled: CompiledPolicy, owner: UUID, *, freeze: bool = False
    ) -> PolicyRoleContext | None:
        if not compiled.source.spec.role_overrides:
            return None
        facts = self.roles.global_roles_in_transaction(
            db, role_query(compiled, owner, self.runtime.namespace), freeze=freeze
        )
        return select_role_context(compiled, facts)

    def rules_in_transaction(
        self, db: Session, *, actor_id: UUID | None = None
    ) -> BasicReservationRules:
        """Shared current rules only; this neither grants access nor assesses usage."""
        selection = self._current(db)
        if selection is None:
            return self.runtime.rules
        compiled = self._source(db, selection)
        if actor_id is not None:
            context = self._roles(db, compiled, actor_id)
            return resolve_limits(compiled, self.runtime.nodes[0].node_id, context).rules
        return BasicReservationRules(**compiled.source.spec.reservation.model_dump())

    @staticmethod
    def _request(
        method: CurrentUsageNode, period: PolicyTimeWindow, at: datetime
    ) -> CurrentPeriodCoverageRequest:
        schedule = method.coverage_schedule
        if schedule is None:
            raise DomainError("QUOTA_NOT_READY", "Quota daily sources are unavailable", 503)
        zone = ZoneInfo(schedule.calendar.timezone)
        first, current = period.start_at.astimezone(zone).date(), at.astimezone(zone).date()
        return CurrentPeriodCoverageRequest(
            query=UsageWindowQuery(
                node_id=method.node_id,
                start_at=period.start_at,
                end_at=at,
                timezone=schedule.calendar.timezone,
            ),
            configuration=schedule.configuration,
            daily_snapshot_ids=tuple(
                day.snapshot_id
                for day in daily_coverage_targets(schedule, first)
                if day.day < current
            ),
        )

    def begin_in_transaction(
        self, db: Session, actor: ActorContext, node_id: str, query: AvailabilityQuery
    ) -> _QuotaAdmission | None:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = AvailabilityQuery.model_validate(query.model_dump(mode="json"))
        selection = self._current(db)
        if selection is None:
            return None
        method = next((node for node in self.runtime.nodes if node.node_id == node_id), None)
        if method is None:
            raise DomainError("QUOTA_NOT_READY", "Active policy has no configured node source", 503)
        compiled = self._source(db, selection)
        role_context = self._roles(db, compiled, actor.actor_id, freeze=True)
        effective = resolve_limits(compiled, node_id, role_context)
        self._inventory(db, method, query)
        at = self._now()
        if at < selection.published_at:
            raise DomainError("QUOTA_NOT_READY", "Quota clock precedes activation", 503)
        quota = compiled.source.spec.quota
        assert isinstance(quota, NodeQuotaRules)
        limit = effective.limit
        period = policy_quota_window(
            compiled.source.spec,
            query.start_at
            if selection.request.quota_period_basis == "reservation_start_week"
            else at,
        )
        captured = None
        minimum = upper = Fraction()
        if isinstance(limit, LimitedQuota) and at > period.start_at:
            captured = self.captures.capture_in_transaction(
                db, actor, self._request(method, period, at)
            )
            if any(
                (row.posting_configuration_fingerprint, row.timing_fingerprint)
                != (
                    method.expected_posting_configuration_fingerprint,
                    method.expected_timing_fingerprint,
                )
                for row in captured.residency.amounts
            ):
                raise DomainError(
                    "QUOTA_NOT_READY", "Quota usage method requires verification", 503
                )
            balance = recorded_quota_balance(
                limit, compiled.source.spec.gpu_time_weights, captured.residency, captured.coverage
            )
            minimum = fraction(balance.minimum_used_gpu_seconds)
            if (
                not balance.current_ledger_revisions_verified
                or balance.captured_usage_upper_bound_gpu_seconds is None
            ):
                raise DomainError(
                    "QUOTA_NOT_READY", "Current usage is still being verified; retry shortly", 503
                )
            upper = fraction(balance.captured_usage_upper_bound_gpu_seconds)
        result = _QuotaAdmission(
            actor,
            query,
            node_id,
            selection,
            method,
            compiled,
            period,
            limit,
            at,
            captured,
            minimum,
            upper,
            effective.rules,
            role_context,
        )
        self._proof(db, result)
        return result

    def _proof(self, db: Session, value: _QuotaAdmission) -> FormalQuotaAdmissionEvidence:
        inventory = self._inventory(db, value.method, value.query)
        at = self._now()
        if at < value.captured_until or at >= value.period.end_at:
            raise DomainError("QUOTA_NOT_READY", "Quota period changed; retry the request", 503)
        if isinstance(value.limit, UnlimitedQuota):
            assert value.selection.source_id is not None
            assert value.selection.request.quota_period_basis is not None
            unlimited = UnlimitedQuotaAdmissionEvidence.model_construct(
                role_context=value.role_context,
                owner_id=value.actor.actor_id,
                node_id=value.node_id,
                query=value.query,
                enforcement=value.selection.reference,
                runtime_fingerprint=self.runtime.fingerprint,
                source_id=value.selection.source_id,
                source_fingerprint=value.compiled.fingerprint,
                quota_period_basis=value.selection.request.quota_period_basis,
                period=value.period,
                limit=value.limit,
                assessed_at=at,
                inventory_fingerprint=inventory,
                fingerprint="0" * 64,
            )
            return UnlimitedQuotaAdmissionEvidence.model_validate(
                {
                    **unlimited.model_dump(mode="json"),
                    "fingerprint": unlimited.content_fingerprint(),
                }
            )
        schedule = value.method.coverage_schedule
        assert schedule is not None
        count = len(schedule.configuration.gpu_uuids)
        weights = value.compiled.source.spec.gpu_time_weights
        maximum = max(
            Fraction(row.numerator, row.denominator)
            for row in (weights.default_weight, *(item.weight for item in weights.model_weights))
        )
        extra = count * max(
            0, (at - max(value.captured_until, value.period.start_at)) // timedelta(microseconds=1)
        )
        upper = value.upper + Fraction(extra, 1000000) * maximum
        if upper >= value.limit.gpu_seconds:
            if value.minimum >= value.limit.gpu_seconds:
                raise DomainError(
                    "GPU_QUOTA_REACHED",
                    "Actual GPU usage has reached this node's weekly quota",
                    409,
                )
            raise DomainError(
                "QUOTA_NOT_READY",
                "Remaining quota cannot yet be verified; retry after usage is processed",
                503,
            )
        assert value.selection.source_id is not None
        assert value.selection.request.quota_period_basis is not None
        draft = QuotaAdmissionEvidence.model_construct(
            role_context=value.role_context,
            owner_id=value.actor.actor_id,
            node_id=value.node_id,
            query=value.query,
            enforcement=value.selection.reference,
            runtime_fingerprint=self.runtime.fingerprint,
            source_id=value.selection.source_id,
            source_fingerprint=value.compiled.fingerprint,
            quota_period_basis=value.selection.request.quota_period_basis,
            period=value.period,
            limit=value.limit,
            basis="captured_usage" if value.captured is not None else "period_not_started",
            captured_until=value.captured_until,
            assessed_at=at,
            configured_gpu_count=count,
            maximum_model_weight=exact_seconds(maximum),
            minimum_used_gpu_seconds=exact_seconds(value.minimum),
            captured_usage_upper_bound_gpu_seconds=exact_seconds(value.upper),
            after_capture_capacity_gpu_microseconds=extra,
            usage_upper_bound_gpu_seconds=exact_seconds(upper),
            inputs_fingerprint=value.captured.fingerprint if value.captured else None,
            ledger=value.captured.frozen_head if value.captured else None,
            inventory_fingerprint=inventory,
            fingerprint="0" * 64,
        )
        return QuotaAdmissionEvidence.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
        )

    def finish_in_transaction(
        self,
        db: Session,
        value: _QuotaAdmission | None,
        *,
        rules: BasicReservationRules | None = None,
    ) -> FormalQuotaAdmissionEvidence | None:
        if value is None:
            if rules is not None and (self._current(db) is not None or rules != self.runtime.rules):
                raise DomainError(
                    "QUOTA_NOT_READY", "Reservation policy changed; retry the request", 503
                )
            return None
        current = self._current(db)
        if current is None or current.reference != value.selection.reference:
            raise DomainError(
                "QUOTA_NOT_READY", "Active quota policy changed; retry the request", 503
            )
        if rules is not None and rules != value.rules:
            raise DomainError(
                "QUOTA_NOT_READY", "Reservation rules differ from the selected policy", 503
            )
        if self._roles(db, value.compiled, value.actor.actor_id) != value.role_context:
            raise DomainError(
                "QUOTA_NOT_READY", "Current policy roles changed; retry the request", 503
            )
        if value.captured is not None:
            self.captures.verify_in_transaction(db, value.actor, value.captured)
        return self._proof(db, value)
