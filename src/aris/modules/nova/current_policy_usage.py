"""A shadow selection applied to own recorded totals; never a booking authorization."""

from collections.abc import Callable
from datetime import UTC, datetime
from fractions import Fraction
from typing import Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.current_coverage_progress import (
    CurrentDayCoverageProgress,
    CurrentDayCoverageQuery,
)
from aris.modules.lyra.recorded_model_totals import RecordedModelTotals
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_publication_schemas import (
    PolicyPublicationSummary,
    PublicationReference,
)
from aris.modules.nova.policy_publication_service import PolicyPublicationService
from aris.modules.nova.policy_schemas import NodeQuotaRules, PolicyContract, PolicyName, QuotaLimit
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_source import CompiledPolicy, compile_policy
from aris.modules.nova.policy_units import (
    PolicyTimeWindow,
    policy_quota_window,
    weighted_gpu_seconds,
)
from aris.modules.nova.quota_history_service import exact_seconds


class CurrentUsageNode(PolicyContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    expected_posting_configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_timing_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_coverage_configuration_fingerprint: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )


class CurrentPolicyUsageQuery(PolicyContract):
    name: PolicyName
    node_id: str = Field(min_length=1, max_length=128)
    expected_current: PublicationReference


class RecordedModelsReader(Protocol):
    def model_totals(
        self, actor: ActorContext, query: UsageHistoryQuery
    ) -> RecordedModelTotals: ...


class DayProgressReader(Protocol):
    def read(
        self, actor: ActorContext, query: CurrentDayCoverageQuery
    ) -> CurrentDayCoverageProgress: ...


class CurrentPolicyUsage(PolicyContract):
    assessment_scope: Literal["shadow_current_recorded_usage"] = "shadow_current_recorded_usage"
    admission_authorized: Literal[False] = False
    quota_usage_available: Literal[False] = False
    verified_short_gaps_included: Literal[False] = False
    remaining_gpu_seconds: None = None
    owner_id: UUID
    node_id: str
    publication: PolicyPublicationSummary
    period: PolicyTimeWindow
    assessed_at: AwareDatetime
    limit: QuotaLimit | None
    evidence: RecordedModelTotals | None
    recorded_weighted_gpu_seconds: ExactGpuSeconds | None
    day_progress: CurrentDayCoverageProgress | None = None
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
            not self.period.start_at <= self.assessed_at < self.period.end_at
            or self.assessed_at < self.publication.published_at
            or (self.evidence is None and self.assessed_at != self.period.start_at)
            or self.publication.mode != "shadow"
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
            or self.fingerprint
            != approval_fingerprint("current_recorded_usage", self, exclude={"fingerprint"})
        ):
            raise ValueError("Current recorded assessment differs from its bound own evidence")
        return self


def assess_current_recorded_usage(
    compiled: CompiledPolicy,
    publication: PolicyPublicationSummary,
    actor: ActorContext,
    method: CurrentUsageNode,
    at: datetime,
    evidence: RecordedModelTotals | None,
    day_progress: CurrentDayCoverageProgress | None = None,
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
        if spec.role_overrides:
            reason = "ROLE_OVERRIDES_NOT_EVALUATED"
            limit = None
        elif any(
            (item.posting_configuration_fingerprint, item.timing_fingerprint)
            != (
                method.expected_posting_configuration_fingerprint,
                method.expected_timing_fingerprint,
            )
            for item in evidence.amounts
        ):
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
    draft = CurrentPolicyUsage.model_construct(
        owner_id=actor.actor_id,
        node_id=method.node_id,
        publication=publication,
        period=period,
        assessed_at=at,
        limit=limit,
        evidence=evidence,
        recorded_weighted_gpu_seconds=used,
        day_progress=day_progress,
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
        publications: PolicyPublicationService,
        usage: RecordedModelsReader,
        nodes: tuple[CurrentUsageNode, ...],
        *,
        clock: Callable[[], datetime] | None = None,
        day_progress: DayProgressReader | None = None,
    ) -> None:
        if not 1 <= len(nodes) <= 8 or len({node.node_id for node in nodes}) != len(nodes):
            raise ValueError("Current usage requires explicit unique node methods")
        self.publications, self.usage, self.nodes = publications, usage, nodes
        self.clock = clock or (lambda: datetime.now(UTC))
        self.day_progress = day_progress

    def read(self, actor: ActorContext, query: CurrentPolicyUsageQuery) -> CurrentPolicyUsage:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = CurrentPolicyUsageQuery.model_validate(query.model_dump(mode="json"))
        method = next((node for node in self.nodes if node.node_id == query.node_id), None)
        if method is None:
            raise DomainError("NOT_FOUND", "Current usage is unavailable for this node", 404)
        before = self.publications.history(actor, query.name, limit=1).current
        if before is None or before.reference != query.expected_current:
            raise DomainError("CONFLICT", "The current trial policy changed; refresh it first", 409)
        source = self.publications.catalog.exact(actor, before.source)
        compiled = compile_policy(source.source)
        at = self.clock()
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Current policy usage requires a zoned clock")
        at = at.astimezone(UTC)
        if at < before.published_at:
            raise DomainError("CONFLICT", "The current usage clock precedes publication", 409)
        period = policy_quota_window(compiled.source.spec, at)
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
            if at > period.start_at
            else None
        )
        progress = None
        if method.expected_coverage_configuration_fingerprint is not None:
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
        result = assess_current_recorded_usage(
            compiled, before, actor, method, at, evidence, progress
        )
        after = self.publications.history(actor, query.name, limit=1).current
        if after != before:
            raise DomainError("CONFLICT", "The trial policy changed during the read", 409)
        return result
