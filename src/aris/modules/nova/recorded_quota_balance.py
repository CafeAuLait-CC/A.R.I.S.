"""A remaining-credit upper bound; unobserved usage is never assumed to be zero."""

from fractions import Fraction
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from aris.modules.lyra.current_period_schemas import CurrentPeriodCoverage
from aris.modules.lyra.recorded_model_totals import RecordedModelTotals
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_schemas import GpuTimeWeights, LimitedQuota, PolicyContract
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_units import weighted_gpu_seconds
from aris.modules.nova.quota_history_service import exact_seconds


def fraction(value: ExactGpuSeconds) -> Fraction:
    return Fraction(value.numerator, value.denominator)


class RecordedQuotaBalance(PolicyContract):
    assessment_scope: Literal["recorded_remaining_upper_bound"] = "recorded_remaining_upper_bound"
    admission_authorized: Literal[False] = False
    complete_usage_assessed: Literal[False] = False
    owner_id: UUID
    node_id: str
    limit_gpu_seconds: int = Field(ge=0, strict=True)
    minimum_used_gpu_seconds: ExactGpuSeconds
    remaining_upper_bound_gpu_seconds: ExactGpuSeconds
    verified_short_gaps_included: bool = Field(strict=True)
    model_weight_basis: Literal["recorded_models", "uniform_session", "minimum_session_weight"]
    residency_evidence_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    period_coverage_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return approval_fingerprint("recorded_quota_balance", self, exclude={"fingerprint"})

    @model_validator(mode="after")
    def exact_bound(self) -> "RecordedQuotaBalance":
        if (
            fraction(self.remaining_upper_bound_gpu_seconds)
            != max(Fraction(), self.limit_gpu_seconds - fraction(self.minimum_used_gpu_seconds))
            or self.verified_short_gaps_included != (self.model_weight_basis != "recorded_models")
            or (self.verified_short_gaps_included and self.period_coverage_fingerprint is None)
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Remaining-credit bound differs from the verified minimum usage")
        return self


def recorded_quota_balance(
    limit: LimitedQuota,
    weights: GpuTimeWeights,
    residency: RecordedModelTotals,
    coverage: CurrentPeriodCoverage | None,
) -> RecordedQuotaBalance:
    residency = RecordedModelTotals.model_validate(residency.model_dump(mode="json"))
    weights = GpuTimeWeights.model_validate(weights.model_dump(mode="json"))
    minimum = sum(
        (
            weighted_gpu_seconds(1, row.model, weights) * row.recorded_microseconds
            for row in residency.amounts
        ),
        Fraction(),
    )
    included = False
    basis: Literal["recorded_models", "uniform_session", "minimum_session_weight"] = (
        "recorded_models"
    )
    if coverage is not None:
        coverage = CurrentPeriodCoverage.model_validate(coverage.model_dump(mode="json"))
        if (
            coverage.query.owner_id != residency.owner_id
            or coverage.query.node_id != residency.query.node_id
            or (coverage.query.start_at, coverage.query.end_at, coverage.query.timezone)
            != (residency.query.start_at, residency.query.end_at, residency.query.timezone)
        ):
            raise ValueError("Remaining-credit sources refer to different people or periods")
        if coverage.own_verified_session_microseconds is not None:
            rates = {
                Fraction(rate.numerator, rate.denominator)
                for rate in (weights.default_weight, *(row.weight for row in weights.model_weights))
            }
            # A session total has no per-model breakdown. The minimum configured
            # rate keeps this a valid lower usage bound even on mixed GPU models.
            session = Fraction(coverage.own_verified_session_microseconds, 1000000) * min(rates)
            if session >= minimum:
                minimum = session
                included = True
                basis = "uniform_session" if len(rates) == 1 else "minimum_session_weight"
    draft = RecordedQuotaBalance.model_construct(
        owner_id=residency.owner_id,
        node_id=residency.query.node_id,
        limit_gpu_seconds=limit.gpu_seconds,
        minimum_used_gpu_seconds=exact_seconds(minimum),
        remaining_upper_bound_gpu_seconds=exact_seconds(
            max(Fraction(), limit.gpu_seconds - minimum)
        ),
        verified_short_gaps_included=included,
        model_weight_basis=basis,
        residency_evidence_fingerprint=residency.fingerprint,
        period_coverage_fingerprint=coverage.fingerprint if coverage is not None else None,
        fingerprint="0" * 64,
    )
    return RecordedQuotaBalance.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
