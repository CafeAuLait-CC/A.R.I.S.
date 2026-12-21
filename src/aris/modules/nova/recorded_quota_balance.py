"""A remaining-credit upper bound; unobserved usage is never assumed to be zero."""

from fractions import Fraction
from typing import Literal, NotRequired, TypedDict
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


CapturedBoundReason = Literal[
    "CAPTURED_SOURCES_ALIGNED",
    "RESIDENCY_WITHIN_UNCERTAINTY",
    "COVERAGE_NOT_AVAILABLE",
    "SOURCE_REVIEW_REQUIRED",
    "SESSION_NOT_ASSESSED",
    "RESIDENCY_CAPTURE_MISMATCH",
    "LEDGER_REVISED",
]


class _CapturedBound(TypedDict):
    captured_bound_reason: CapturedBoundReason
    captured_usage_upper_bound_gpu_seconds: NotRequired[ExactGpuSeconds]
    captured_uncertainty_gpu_microseconds: NotRequired[int]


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
    captured_usage_upper_bound_gpu_seconds: ExactGpuSeconds | None = None
    captured_remaining_lower_bound_gpu_seconds: ExactGpuSeconds | None = None
    captured_uncertainty_gpu_microseconds: int | None = Field(default=None, ge=0, strict=True)
    captured_bound_reason: CapturedBoundReason = "COVERAGE_NOT_AVAILABLE"
    current_ledger_revisions_verified: bool = Field(default=False, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return approval_fingerprint("recorded_quota_balance", self, exclude={"fingerprint"})

    @model_validator(mode="after")
    def exact_bound(self) -> "RecordedQuotaBalance":
        upper = self.captured_usage_upper_bound_gpu_seconds
        remaining = self.captured_remaining_lower_bound_gpu_seconds
        if (
            fraction(self.remaining_upper_bound_gpu_seconds)
            != max(Fraction(), self.limit_gpu_seconds - fraction(self.minimum_used_gpu_seconds))
            or self.verified_short_gaps_included != (self.model_weight_basis != "recorded_models")
            or (self.verified_short_gaps_included and self.period_coverage_fingerprint is None)
            or (upper is not None)
            != (
                self.captured_bound_reason
                in ("CAPTURED_SOURCES_ALIGNED", "RESIDENCY_WITHIN_UNCERTAINTY")
            )
            or (
                self.captured_bound_reason == "RESIDENCY_WITHIN_UNCERTAINTY"
                and not self.current_ledger_revisions_verified
            )
            or (upper is None) != (remaining is None)
            or (upper is None) != (self.captured_uncertainty_gpu_microseconds is None)
            or (self.current_ledger_revisions_verified and self.period_coverage_fingerprint is None)
            or (
                upper is not None
                and (
                    self.period_coverage_fingerprint is None
                    or fraction(upper) < fraction(self.minimum_used_gpu_seconds)
                    or remaining is None
                    or fraction(remaining)
                    != max(Fraction(), self.limit_gpu_seconds - fraction(upper))
                )
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Remaining-credit bound differs from the verified minimum usage")
        return self


def _captured_upper_bound(
    weights: GpuTimeWeights,
    residency: RecordedModelTotals,
    coverage: CurrentPeriodCoverage | None,
    minimum: Fraction,
) -> _CapturedBound:
    # This is a bound on the supplied captures, not an admission certificate.
    # Revisions after their fixed ledger heads need a separate live check.
    if coverage is None:
        return {"captured_bound_reason": "COVERAGE_NOT_AVAILABLE"}
    if coverage.requires_review:
        return {"captured_bound_reason": "SOURCE_REVIEW_REQUIRED"}
    if coverage.ledger_check is not None and (
        not coverage.ledger_check.sources_unchanged
        or not coverage.ledger_check.anchor_unchanged
        or coverage.ledger_check.anchor != residency.ledger
    ):
        return {"captured_bound_reason": "LEDGER_REVISED"}
    verified = coverage.own_verified_microseconds
    excess = residency.recorded_microseconds - (verified or 0)
    if excess and (
        verified is None
        or coverage.ledger_check is None
        or coverage.ledger_check.checked_through != residency.ledger
        or not 0 < excess <= coverage.unknown_gpu_microseconds + coverage.pending_gpu_microseconds
    ):
        return {"captured_bound_reason": "RESIDENCY_CAPTURE_MISMATCH"}
    uncertainty = (
        coverage.unknown_gpu_microseconds
        + coverage.uncovered_gpu_microseconds
        + coverage.pending_gpu_microseconds
    )
    for part in coverage.parts:
        if part.source_fingerprint is None:
            # The entire missing part is already pending, including any sessions.
            continue
        if (
            part.unverified_short_gap_microseconds is None
            or part.session_boundary_uncertainty_gpu_microseconds is None
        ):
            return {"captured_bound_reason": "SESSION_NOT_ASSESSED"}
        uncertainty += (
            part.unverified_short_gap_microseconds
            + part.session_boundary_uncertainty_gpu_microseconds
        )
    maximum_rate = max(
        Fraction(rate.numerator, rate.denominator)
        for rate in (weights.default_weight, *(row.weight for row in weights.model_weights))
    )
    weighted = sum(
        (
            weighted_gpu_seconds(1, row.model, weights) * row.recorded_microseconds
            for row in residency.amounts
        ),
        Fraction(),
    )
    gaps = coverage.own_verified_retained_gap_microseconds or 0
    if excess:
        # Residency can already include time still unknown or pending in coverage.
        # Bound the entire verified portion and every uncertain GPU second at
        # the highest rate, without charging the overlapping residency twice.
        capacity = (verified or 0) + gaps + uncertainty
        return {
            "captured_bound_reason": "RESIDENCY_WITHIN_UNCERTAINTY",
            "captured_usage_upper_bound_gpu_seconds": exact_seconds(
                max(minimum, Fraction(capacity, 1000000) * maximum_rate)
            ),
            "captured_uncertainty_gpu_microseconds": uncertainty,
        }
    upper = weighted + Fraction(gaps + uncertainty, 1000000) * maximum_rate
    # Uncertain categories may overlap. Summing them overestimates possible use,
    # which is intentional for this upper bound; the original totals stay intact.
    return {
        "captured_bound_reason": "CAPTURED_SOURCES_ALIGNED",
        "captured_usage_upper_bound_gpu_seconds": exact_seconds(max(minimum, upper)),
        "captured_uncertainty_gpu_microseconds": uncertainty,
    }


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
    captured = _captured_upper_bound(weights, residency, coverage, minimum)
    captured_upper = captured.get("captured_usage_upper_bound_gpu_seconds")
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
        **captured,
        current_ledger_revisions_verified=(
            coverage is not None
            and coverage.ledger_check is not None
            and coverage.ledger_check.sources_unchanged
            and coverage.ledger_check.anchor_unchanged
            and coverage.ledger_check.anchor == residency.ledger
        ),
        captured_remaining_lower_bound_gpu_seconds=(
            exact_seconds(max(Fraction(), limit.gpu_seconds - fraction(captured_upper)))
            if isinstance(captured_upper, ExactGpuSeconds)
            else None
        ),
        fingerprint="0" * 64,
    )
    return RecordedQuotaBalance.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
