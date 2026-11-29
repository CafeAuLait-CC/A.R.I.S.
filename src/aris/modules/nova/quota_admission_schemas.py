"""Compact immutable evidence for one formal reservation admission."""

from datetime import timedelta
from fractions import Fraction
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.nova.availability_schemas import AvailabilityQuery
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_enforcement_schemas import QuotaPeriodBasis
from aris.modules.nova.policy_publication_schemas import PublicationReference
from aris.modules.nova.policy_role_context import RoleScopedEvidence
from aris.modules.nova.policy_schemas import LimitedQuota, UnlimitedQuota
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_units import PolicyTimeWindow


def exact(value: ExactGpuSeconds) -> Fraction:
    return Fraction(value.numerator, value.denominator)


class QuotaAdmissionEvidence(RoleScopedEvidence):
    assessment_scope: Literal["formal_quota_admission"] = "formal_quota_admission"
    reservation_precharge: Literal[False] = False
    owner_id: UUID
    node_id: str = Field(min_length=1, max_length=128)
    query: AvailabilityQuery
    enforcement: PublicationReference
    runtime_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_id: UUID
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    quota_period_basis: QuotaPeriodBasis
    period: PolicyTimeWindow
    limit: LimitedQuota
    basis: Literal["captured_usage", "period_not_started"]
    captured_until: AwareDatetime
    assessed_at: AwareDatetime
    configured_gpu_count: int = Field(ge=1, le=128, strict=True)
    maximum_model_weight: ExactGpuSeconds
    minimum_used_gpu_seconds: ExactGpuSeconds
    captured_usage_upper_bound_gpu_seconds: ExactGpuSeconds
    after_capture_capacity_gpu_microseconds: int = Field(ge=0, strict=True)
    usage_upper_bound_gpu_seconds: ExactGpuSeconds
    inputs_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    ledger: UsageLedgerHead | None = None
    inventory_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return approval_fingerprint("formal_quota_admission", self, exclude={"fingerprint"})

    @model_validator(mode="after")
    def exact_decision(self) -> "QuotaAdmissionEvidence":
        elapsed = max(
            0,
            (self.assessed_at - max(self.captured_until, self.period.start_at))
            // timedelta(microseconds=1),
        )
        if (
            (
                self.role_context is not None
                and self.role_context.facts.query.user_id != self.owner_id
            )
            or self.captured_until > self.assessed_at
            or self.assessed_at >= self.period.end_at
            or exact(self.maximum_model_weight) <= 0
            or exact(self.minimum_used_gpu_seconds)
            > exact(self.captured_usage_upper_bound_gpu_seconds)
            or self.after_capture_capacity_gpu_microseconds != elapsed * self.configured_gpu_count
            or exact(self.usage_upper_bound_gpu_seconds)
            != exact(self.captured_usage_upper_bound_gpu_seconds)
            + Fraction(self.after_capture_capacity_gpu_microseconds, 1000000)
            * exact(self.maximum_model_weight)
            or (self.basis == "captured_usage") != (self.inputs_fingerprint is not None)
            or (self.basis == "captured_usage") != (self.ledger is not None)
            or (self.ledger is not None and self.ledger.node_id != self.node_id)
            or (
                self.limit.kind == "limited"
                and exact(self.usage_upper_bound_gpu_seconds) >= self.limit.gpu_seconds
            )
            or (
                self.basis == "period_not_started"
                and (
                    self.captured_until > self.period.start_at
                    or self.minimum_used_gpu_seconds.numerator != 0
                    or self.captured_usage_upper_bound_gpu_seconds.numerator != 0
                )
            )
            or (
                self.basis == "captured_usage"
                and not self.period.start_at < self.captured_until < self.period.end_at
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Quota admission differs from its bounded source and decision")
        return self


class UnlimitedQuotaAdmissionEvidence(RoleScopedEvidence):
    """An explicit lack of a usage ceiling, never a claim that actual usage is zero."""

    assessment_scope: Literal["formal_quota_admission"] = "formal_quota_admission"
    reservation_precharge: Literal[False] = False
    usage_assessed: Literal[False] = False
    owner_id: UUID
    node_id: str = Field(min_length=1, max_length=128)
    query: AvailabilityQuery
    enforcement: PublicationReference
    runtime_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_id: UUID
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    quota_period_basis: QuotaPeriodBasis
    period: PolicyTimeWindow
    limit: UnlimitedQuota
    basis: Literal["unlimited"] = "unlimited"
    assessed_at: AwareDatetime
    inventory_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return approval_fingerprint("formal_quota_admission", self, exclude={"fingerprint"})

    @model_validator(mode="after")
    def exact_unlimited_decision(self) -> "UnlimitedQuotaAdmissionEvidence":
        selected = (
            self.query.start_at
            if self.quota_period_basis == "reservation_start_week"
            else self.assessed_at
        )
        if (
            (
                self.role_context is not None
                and self.role_context.facts.query.user_id != self.owner_id
            )
            or not self.period.start_at <= selected < self.period.end_at
            or self.assessed_at >= self.period.end_at
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Unlimited admission differs from its explicit source and period")
        return self


FormalQuotaAdmissionEvidence = Annotated[
    QuotaAdmissionEvidence | UnlimitedQuotaAdmissionEvidence, Field(discriminator="basis")
]
