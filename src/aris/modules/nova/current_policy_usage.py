"""A shadow selection applied to own recorded totals; never a booking authorization."""

from collections.abc import Callable
from datetime import UTC, datetime
from fractions import Fraction
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.service import AccessService
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.current_coverage_progress import (
    CurrentDayCoverageProgress,
    CurrentDayCoverageQuery,
)
from aris.modules.lyra.current_period_schemas import (
    CurrentPeriodCoverage,
    CurrentPeriodCoverageRequest,
)
from aris.modules.lyra.recorded_model_totals import RecordedModelAmount, RecordedModelTotals
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference, PolicySourceView
from aris.modules.nova.policy_publication_schemas import (
    PolicyPublicationPage,
    PublicationReference,
)
from aris.modules.nova.policy_role_context import (
    PolicyRoleContext,
    RoleScopedEvidence,
    resolve_limits,
    role_query,
    select_role_context,
)
from aris.modules.nova.policy_schemas import NodeQuotaRules, PolicyContract, PolicyName, QuotaLimit
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_source import CompiledPolicy, compile_policy
from aris.modules.nova.policy_units import (
    PolicyTimeWindow,
    policy_quota_window,
    weighted_gpu_seconds,
)
from aris.modules.nova.policy_usage_selection import UsageSelection, UsageSelectionPage
from aris.modules.nova.quota_history_service import exact_seconds
from aris.modules.nova.recorded_quota_balance import RecordedQuotaBalance, recorded_quota_balance


class CurrentUsageNode(PolicyContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    expected_posting_configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_timing_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_coverage_configuration_fingerprint: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )
    coverage_schedule: CoverageScheduleDefinition | None = None

    @model_validator(mode="after")
    def bound_daily_calendar(self) -> "CurrentUsageNode":
        schedule = self.coverage_schedule
        if schedule is not None and (
            not schedule.daily_rollups
            or schedule.calendar.scope.id != self.node_id
            or schedule.configuration.fingerprint
            != self.expected_coverage_configuration_fingerprint
            or schedule.configuration.recording.fingerprint
            != self.expected_posting_configuration_fingerprint
            or schedule.configuration.recording.timing_fingerprint
            != self.expected_timing_fingerprint
        ):
            raise ValueError("Current daily sources must match their explicit usage method")
        return self

    def accepts_historical_timing(self, fingerprint: str) -> bool:
        if self.expected_timing_fingerprint == fingerprint:
            return True
        schedule = self.coverage_schedule
        if schedule is None or schedule.configuration.handoff is None:
            return False
        trace = schedule.configuration.trace
        if trace.continuity.owner_accounting != "independent_users":
            return False
        # The new classification counts each resident user, while the approved
        # observation gap and formation thresholds remain exactly the same.
        predecessor = trace.continuity.model_copy(update={"owner_accounting": "exclusive"})
        return (
            schedule.configuration.handoff.predecessor_timing_fingerprint == fingerprint
            and residency_fingerprint(predecessor, trace.formation) == fingerprint
        )

    def accepts_model_amount(self, amount: RecordedModelAmount) -> bool:
        pair = (amount.posting_configuration_fingerprint, amount.timing_fingerprint)
        expected = (
            self.expected_posting_configuration_fingerprint,
            self.expected_timing_fingerprint,
        )
        schedule = self.coverage_schedule
        handoff = schedule.configuration.handoff if schedule is not None else None
        if handoff is None:
            return pair == expected
        # These bounds are clipped from the verified index selection, including
        # legitimate old measurements that began before this natural week.
        if amount.start_at is None or amount.end_at is None:
            return False
        cutover = handoff.cutover.compute_observed_at
        if pair == expected:
            return amount.start_at >= cutover
        return (
            pair
            == (
                handoff.predecessor_posting_configuration_fingerprint,
                handoff.predecessor_timing_fingerprint,
            )
            and self.accepts_historical_timing(amount.timing_fingerprint)
            and handoff.prefix_start_at <= amount.start_at < amount.end_at <= cutover
        )


class CurrentPolicyUsageScope(PolicyContract):
    name: PolicyName
    node_id: str = Field(min_length=1, max_length=128)


class CurrentPolicyUsageQuery(CurrentPolicyUsageScope):
    expected_current: PublicationReference


class RecordedModelsReader(Protocol):
    def model_totals(
        self, actor: ActorContext, query: UsageHistoryQuery
    ) -> RecordedModelTotals: ...


class DayProgressReader(Protocol):
    def read(
        self, actor: ActorContext, query: CurrentDayCoverageQuery
    ) -> CurrentDayCoverageProgress: ...


class CurrentPeriodReader(Protocol):
    def read(
        self, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> CurrentPeriodCoverage: ...


@runtime_checkable
class PeriodWithProgressReader(Protocol):
    @property
    def progress_reader(self) -> DayProgressReader: ...

    def read_with_progress(
        self, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> tuple[CurrentPeriodCoverage, CurrentDayCoverageProgress]: ...


@runtime_checkable
class PeriodWithTotalsReader(PeriodWithProgressReader, Protocol):
    @property
    def totals_reader(self) -> RecordedModelsReader | None: ...

    def read_with_totals(
        self, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> tuple[RecordedModelTotals, CurrentPeriodCoverage, CurrentDayCoverageProgress]: ...


class CurrentPolicyCatalogReader(Protocol):
    def exact(self, actor: ActorContext, reference: PolicySourceReference) -> PolicySourceView: ...


class CurrentPolicyPublicationReader(Protocol):
    @property
    def catalog(self) -> CurrentPolicyCatalogReader: ...

    def history(
        self, actor: ActorContext, name: str, *, before: int | None = None, limit: int = 10
    ) -> PolicyPublicationPage | UsageSelectionPage: ...


@runtime_checkable
class BoundSelectionReader(Protocol):
    def selected_source(
        self, actor: ActorContext, name: str
    ) -> tuple[UsageSelection, PolicySourceView] | None: ...


class CurrentPolicyUsage(RoleScopedEvidence):
    assessment_scope: Literal["shadow_current_recorded_usage", "formal_current_recorded_usage"] = (
        "shadow_current_recorded_usage"
    )
    admission_authorized: Literal[False] = False
    quota_usage_available: Literal[False] = False
    verified_short_gaps_included: Literal[False] = False
    remaining_gpu_seconds: None = None
    owner_id: UUID
    node_id: str
    publication: UsageSelection
    period: PolicyTimeWindow
    assessed_at: AwareDatetime
    limit: QuotaLimit | None
    evidence: RecordedModelTotals | None
    recorded_weighted_gpu_seconds: ExactGpuSeconds | None
    day_progress: CurrentDayCoverageProgress | None = None
    period_coverage: CurrentPeriodCoverage | None = None
    recorded_balance: RecordedQuotaBalance | None = None
    state: Literal["recorded_below_limit", "recorded_limit_reached", "unlimited", "not_evaluated"]
    reason: Literal[
        "RECORDED_LOWER_BOUND_ONLY",
        "RECORDED_LIMIT_REACHED",
        "QUOTA_UNLIMITED",
        "USAGE_METHOD_MISMATCH",
        "ROLE_OVERRIDES_NOT_EVALUATED",
        "PERIOD_JUST_STARTED",
    ]
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def fixed_recorded_scope(self) -> "CurrentPolicyUsage":
        if (
            (
                self.role_context is not None
                and self.role_context.facts.query.user_id != self.owner_id
            )
            or not self.period.start_at <= self.assessed_at < self.period.end_at
            or self.assessed_at < self.publication.published_at
            or (self.evidence is None and self.assessed_at != self.period.start_at)
            or self.assessment_scope
            != (
                "formal_current_recorded_usage"
                if self.publication.mode == "enforced"
                else "shadow_current_recorded_usage"
            )
            or (
                self.period_coverage is not None
                and (
                    self.period_coverage.query.node_id != self.node_id
                    or self.period_coverage.query.owner_id != self.owner_id
                    or self.period_coverage.query.start_at != self.period.start_at
                    or self.period_coverage.query.end_at != self.assessed_at
                )
            )
            or (
                self.day_progress is not None
                and (
                    self.day_progress.query.node_id != self.node_id
                    or self.day_progress.query.at != self.assessed_at
                )
            )
            or (
                self.evidence is not None
                and (
                    self.evidence.owner_id != self.owner_id
                    or self.evidence.query.node_id != self.node_id
                    or self.evidence.query.start_at != self.period.start_at
                    or self.evidence.query.end_at != self.assessed_at
                )
            )
            or (self.state == "not_evaluated") != (self.recorded_weighted_gpu_seconds is None)
            or (self.state != "not_evaluated" and self.evidence is None)
            or (
                self.recorded_balance is not None
                and (
                    self.state == "not_evaluated"
                    or self.limit is None
                    or self.limit.kind != "limited"
                    or self.recorded_balance.limit_gpu_seconds != self.limit.gpu_seconds
                    or self.recorded_balance.owner_id != self.owner_id
                    or self.recorded_balance.node_id != self.node_id
                    or self.evidence is None
                    or self.recorded_balance.residency_evidence_fingerprint
                    != self.evidence.fingerprint
                    or self.recorded_balance.period_coverage_fingerprint
                    != (
                        self.period_coverage.fingerprint
                        if self.period_coverage is not None
                        else None
                    )
                )
            )
            or self.fingerprint
            != approval_fingerprint("current_recorded_usage", self, exclude={"fingerprint"})
        ):
            raise ValueError("Current recorded assessment differs from its bound own evidence")
        return self


def assess_current_recorded_usage(
    compiled: CompiledPolicy,
    publication: UsageSelection,
    actor: ActorContext,
    method: CurrentUsageNode,
    at: datetime,
    evidence: RecordedModelTotals | None,
    day_progress: CurrentDayCoverageProgress | None = None,
    period_coverage: CurrentPeriodCoverage | None = None,
    role_context: PolicyRoleContext | None = None,
) -> CurrentPolicyUsage:
    compiled_source = compile_policy(compiled.source)
    if compiled_source != compiled or (
        publication.source.name,
        publication.source.version,
        publication.source_fingerprint,
    ) != (
        compiled.source.metadata.name,
        compiled.source.metadata.version,
        compiled.fingerprint,
    ):
        raise DomainError("CONFLICT", "Current source differs from its shadow selection", 409)
    spec = compiled.source.spec
    if not isinstance(spec.quota, NodeQuotaRules):
        raise DomainError(
            "POLICY_NOT_SUPPORTED", "Current usage requires per-node quota rules", 409
        )
    limit = next(
        (row.limit for row in spec.quota.node_limits if row.node_id == method.node_id), None
    )
    if limit is None:
        raise DomainError(
            "POLICY_NOT_SUPPORTED", "This node has no quota in the selected source", 409
        )
    if role_context is not None:
        if role_context.facts.query.user_id != actor.actor_id:
            raise DomainError("CONFLICT", "Current policy role owner differs", 409)
        limit = resolve_limits(compiled, method.node_id, role_context).limit
    period = policy_quota_window(spec, at)
    if day_progress is not None and (
        day_progress.query.expected_configuration_fingerprint
        != method.expected_coverage_configuration_fingerprint
        or day_progress.query.node_id != method.node_id
        or day_progress.query.at != at
        or day_progress.query.timezone != spec.timezone
    ):
        raise DomainError(
            "CONFLICT", "Current day progress differs from its configured source", 409
        )
    if period_coverage is not None and (
        period_coverage.configuration_fingerprint
        != method.expected_coverage_configuration_fingerprint
        or period_coverage.query.node_id != method.node_id
        or period_coverage.query.owner_id != actor.actor_id
        or period_coverage.query.timezone != spec.timezone
        or (period_coverage.query.start_at, period_coverage.query.end_at) != (period.start_at, at)
    ):
        raise DomainError(
            "CONFLICT", "Current period coverage differs from its configured source", 409
        )
    state: Literal["recorded_below_limit", "recorded_limit_reached", "unlimited", "not_evaluated"]
    reason: Literal[
        "RECORDED_LOWER_BOUND_ONLY",
        "RECORDED_LIMIT_REACHED",
        "QUOTA_UNLIMITED",
        "USAGE_METHOD_MISMATCH",
        "ROLE_OVERRIDES_NOT_EVALUATED",
        "PERIOD_JUST_STARTED",
    ]
    used = None
    state, reason = "not_evaluated", "PERIOD_JUST_STARTED"
    if evidence is not None:
        if (
            evidence.owner_id != actor.actor_id
            or evidence.query.node_id != method.node_id
            or evidence.query.timezone != spec.timezone
            or (evidence.query.start_at, evidence.query.end_at) != (period.start_at, at)
        ):
            raise DomainError("CONFLICT", "Current usage selection differs", 409)
        if spec.role_overrides and role_context is None:
            reason = "ROLE_OVERRIDES_NOT_EVALUATED"
            limit = None
        elif any(not method.accepts_model_amount(item) for item in evidence.amounts):
            reason = "USAGE_METHOD_MISMATCH"
        else:
            weighted = sum(
                (
                    weighted_gpu_seconds(1, item.model, spec.gpu_time_weights)
                    * item.recorded_microseconds
                    for item in evidence.amounts
                ),
                Fraction(),
            )
            used = exact_seconds(weighted)
            if limit.kind == "unlimited":
                state, reason = "unlimited", "QUOTA_UNLIMITED"
            elif weighted >= limit.gpu_seconds:
                state, reason = "recorded_limit_reached", "RECORDED_LIMIT_REACHED"
            else:
                state, reason = "recorded_below_limit", "RECORDED_LOWER_BOUND_ONLY"
    balance = (
        recorded_quota_balance(limit, spec.gpu_time_weights, evidence, period_coverage)
        if limit is not None
        and limit.kind == "limited"
        and evidence is not None
        and used is not None
        else None
    )
    if balance is not None and balance.remaining_upper_bound_gpu_seconds.numerator == 0:
        state, reason = "recorded_limit_reached", "RECORDED_LIMIT_REACHED"
    draft = CurrentPolicyUsage.model_construct(
        role_context=role_context,
        assessment_scope="formal_current_recorded_usage"
        if publication.mode == "enforced"
        else "shadow_current_recorded_usage",
        owner_id=actor.actor_id,
        node_id=method.node_id,
        publication=publication,
        period=period,
        assessed_at=at,
        limit=limit,
        evidence=evidence,
        recorded_weighted_gpu_seconds=used,
        day_progress=day_progress,
        period_coverage=period_coverage,
        recorded_balance=balance,
        state=state,
        reason=reason,
        fingerprint="0" * 64,
    )
    return CurrentPolicyUsage.model_validate(
        {
            **draft.model_dump(mode="json"),
            "fingerprint": approval_fingerprint(
                "current_recorded_usage", draft, exclude={"fingerprint"}
            ),
        }
    )


class CurrentPolicyUsageService:
    def __init__(
        self,
        publications: CurrentPolicyPublicationReader,
        usage: RecordedModelsReader,
        nodes: tuple[CurrentUsageNode, ...],
        *,
        clock: Callable[[], datetime] | None = None,
        day_progress: DayProgressReader | None = None,
        period_coverage: CurrentPeriodReader | None = None,
        roles: AccessService | None = None,
        namespace: IdentityNamespace | None = None,
    ) -> None:
        if not 1 <= len(nodes) <= 8 or len({node.node_id for node in nodes}) != len(nodes):
            raise ValueError("Current usage requires explicit unique node methods")
        self.publications, self.usage, self.nodes = publications, usage, nodes
        self.clock = clock or (lambda: datetime.now(UTC))
        self.day_progress = day_progress
        self.period_coverage = period_coverage
        if (roles is None) != (namespace is None):
            raise ValueError("Current role reads require an explicit workspace and reader")
        self.roles, self.namespace = roles, namespace

    def read(self, actor: ActorContext, query: CurrentPolicyUsageQuery) -> CurrentPolicyUsage:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = CurrentPolicyUsageQuery.model_validate(query.model_dump(mode="json"))
        method = self._method(query)
        before = self.publications.history(actor, query.name, limit=1).current
        if before is None or before.reference != query.expected_current:
            raise DomainError("CONFLICT", "The current trial policy changed; refresh it first", 409)
        source = self.publications.catalog.exact(actor, before.source)
        return self._evaluate(actor, query, method, before, source)

    def read_selected(
        self, actor: ActorContext, scope: CurrentPolicyUsageScope
    ) -> CurrentPolicyUsage | None:
        """Resolve the server-selected policy without an extra initial history transaction."""
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        scope = CurrentPolicyUsageScope.model_validate(scope.model_dump(mode="json"))
        method = self._method(scope)
        if isinstance(self.publications, BoundSelectionReader):
            selection = self.publications.selected_source(actor, scope.name)
        else:
            current = self.publications.history(actor, scope.name, limit=1).current
            selection = (
                (current, self.publications.catalog.exact(actor, current.source))
                if current is not None
                else None
            )
        if selection is None:
            if self.publications.history(actor, scope.name, limit=1).current is not None:
                raise DomainError("CONFLICT", "The selected policy changed", 409)
            return None
        return self._evaluate(actor, scope, method, *selection)

    def _method(self, query: CurrentPolicyUsageScope) -> CurrentUsageNode:
        method = next((node for node in self.nodes if node.node_id == query.node_id), None)
        if method is None:
            raise DomainError("NOT_FOUND", "Current usage is unavailable for this node", 404)
        return method

    def _evaluate(
        self,
        actor: ActorContext,
        query: CurrentPolicyUsageScope,
        method: CurrentUsageNode,
        before: UsageSelection,
        source: PolicySourceView,
    ) -> CurrentPolicyUsage:
        compiled = compile_policy(source.source)
        role_context = None
        if (
            compiled.source.spec.role_overrides
            and self.roles is not None
            and self.namespace is not None
        ):
            role_context = select_role_context(
                compiled,
                self.roles.global_roles(role_query(compiled, actor.actor_id, self.namespace)),
            )
        at = self.clock()
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Current policy usage requires a zoned clock")
        at = at.astimezone(UTC)
        if at < before.published_at:
            raise DomainError("CONFLICT", "The current usage clock precedes publication", 409)
        period = policy_quota_window(compiled.source.spec, at)
        combined = (
            self.period_coverage
            if at > period.start_at
            and method.expected_coverage_configuration_fingerprint is not None
            and method.coverage_schedule is not None
            and self.day_progress is not None
            and isinstance(self.period_coverage, PeriodWithProgressReader)
            and self.period_coverage.progress_reader is self.day_progress
            else None
        )
        joined = (
            combined
            if isinstance(combined, PeriodWithTotalsReader) and combined.totals_reader is self.usage
            else None
        )
        evidence = (
            self.usage.model_totals(
                actor,
                UsageHistoryQuery(
                    node_id=method.node_id,
                    start_at=period.start_at,
                    end_at=at,
                    timezone=compiled.source.spec.timezone,
                ),
            )
            if at > period.start_at and joined is None
            else None
        )
        progress = None
        if method.expected_coverage_configuration_fingerprint is not None and combined is None:
            if self.day_progress is None:
                raise DomainError(
                    "USAGE_NOT_CONFIGURED", "Current day progress reader is unavailable", 503
                )
            progress = self.day_progress.read(
                actor,
                CurrentDayCoverageQuery(
                    node_id=method.node_id,
                    timezone=compiled.source.spec.timezone,
                    at=at,
                    expected_configuration_fingerprint=method.expected_coverage_configuration_fingerprint,
                ),
            )
        coverage = None
        if method.coverage_schedule is not None and at > period.start_at:
            if self.period_coverage is None:
                raise DomainError(
                    "USAGE_NOT_CONFIGURED", "Current period coverage reader is unavailable", 503
                )
            definition = method.coverage_schedule
            if definition.calendar.timezone != compiled.source.spec.timezone:
                raise DomainError(
                    "POLICY_NOT_SUPPORTED",
                    "Current coverage calendar differs from this policy",
                    409,
                )
            first = period.start_at.astimezone(ZoneInfo(definition.calendar.timezone)).date()
            current = at.astimezone(ZoneInfo(definition.calendar.timezone)).date()
            try:
                request = CurrentPeriodCoverageRequest(
                    query=UsageWindowQuery(
                        node_id=method.node_id,
                        start_at=period.start_at,
                        end_at=at,
                        timezone=definition.calendar.timezone,
                    ),
                    configuration=definition.configuration,
                    daily_snapshot_ids=tuple(
                        day.snapshot_id
                        for day in daily_coverage_targets(definition, first)
                        if day.day < current
                    ),
                    ledger_anchor=evidence.ledger if evidence is not None else None,
                )
            except ValueError:
                raise DomainError(
                    "POLICY_NOT_SUPPORTED",
                    "Current coverage requires its configured natural week",
                    409,
                ) from None
            if joined is not None:
                evidence, coverage, progress = joined.read_with_totals(actor, request)
            elif combined is not None:
                coverage, progress = combined.read_with_progress(actor, request)
            else:
                coverage = self.period_coverage.read(actor, request)
        result = assess_current_recorded_usage(
            compiled, before, actor, method, at, evidence, progress, coverage, role_context
        )
        after = self.publications.history(actor, query.name, limit=1).current
        if after != before:
            raise DomainError("CONFLICT", "The trial policy changed during the read", 409)
        if role_context is not None and self.roles is not None:
            if self.roles.global_roles(role_context.facts.query) != role_context.facts:
                raise DomainError(
                    "CONFLICT", "Current global policy roles changed during the read", 409
                )
        return result
