"""Explicit formal selection, separate from a policy's shadow publication."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.modules.nova.availability_schemas import BasicReservationRules
from aris.modules.nova.current_policy_usage import CurrentUsageNode
from aris.modules.nova.policy_approval_review_schemas import (
    PolicyApprovalReview,
    PolicyApprovalReviewRequirements,
)
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference
from aris.modules.nova.policy_material_schemas import ImplementationReference
from aris.modules.nova.policy_publication_schemas import PublicationReference, PublicationSigner
from aris.modules.nova.policy_schemas import PolicyContract, PolicyName

QuotaPeriodBasis = Literal["reservation_start_week", "current_week"]
ENFORCEMENT_IMPLEMENTATION = "aris:nova:bounded-current-quota:1"
MAX_ENFORCEMENT_BYTES = 65536


class PolicyEnforcementRuntime(PolicyContract):
    namespace: IdentityNamespace
    name: PolicyName
    implementation_ref: ImplementationReference
    rules: BasicReservationRules
    nodes: tuple[CurrentUsageNode, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def supported_sources(self) -> "PolicyEnforcementRuntime":
        if (
            self.rules.max_concurrent_gpus is None
            or len({node.node_id for node in self.nodes}) != len(self.nodes)
            or any(
                node.coverage_schedule is None or not node.coverage_schedule.session_occupancy
                for node in self.nodes
            )
        ):
            raise ValueError("Formal quota requires explicit supported runtime and daily sources")
        return self

    @property
    def fingerprint(self) -> str:
        return approval_fingerprint("policy_enforcement_runtime", self)


class PolicyEnforcementRequirements(PolicyContract):
    review: PolicyApprovalReviewRequirements
    runtime: PolicyEnforcementRuntime
    existing_reservations: Literal["unchanged"] = "unchanged"
    applies_to: Literal["new_and_extended_only"] = "new_and_extended_only"
    reservation_precharge: Literal[False] = False
    usage_basis: Literal["process_residency_with_verified_short_gaps"] = (
        "process_residency_with_verified_short_gaps"
    )

    @model_validator(mode="after")
    def one_namespace(self) -> "PolicyEnforcementRequirements":
        if self.runtime.namespace != self.review.namespace:
            raise ValueError("Formal runtime and review must share their identity namespace")
        return self

    @property
    def fingerprint(self) -> str:
        return approval_fingerprint("policy_enforcement_requirements", self)


class PolicyEnforcementQuery(PolicyContract):
    name: PolicyName
    enabled: bool = Field(strict=True)
    expected_requirements_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_current: PublicationReference | None
    source: PolicySourceReference | None = None
    expected_source_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    expected_shadow: PublicationReference | None = None
    quota_period_basis: QuotaPeriodBasis | None = None

    @model_validator(mode="after")
    def exact_choice(self) -> "PolicyEnforcementQuery":
        if (
            any(
                (value is not None) != self.enabled
                for value in (
                    self.source,
                    self.expected_source_fingerprint,
                    self.expected_shadow,
                    self.quota_period_basis,
                )
            )
            or (self.source is not None and self.source.name != self.name)
            or (not self.enabled and self.expected_current is None)
        ):
            raise ValueError("Formal selection requires its exact source and explicit week rule")
        return self


class ConfigurePolicyEnforcement(PolicyEnforcementQuery):
    expected_review_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def exact_review(self) -> "ConfigurePolicyEnforcement":
        if self.enabled != (self.expected_review_fingerprint is not None):
            raise ValueError("Formal activation requires a current approval review")
        return self


class StoredPolicyEnforcement(PolicyContract):
    id: UUID
    revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    request: ConfigurePolicyEnforcement
    source_id: UUID | None
    requirements: PolicyEnforcementRequirements
    published_by: UUID
    command_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    published_at: AwareDatetime
    signers: tuple[PublicationSigner, ...] = Field(max_length=128)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("published_at")
    @classmethod
    def utc_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    def content_fingerprint(self) -> str:
        return approval_fingerprint("policy_enforcement_record", self, exclude={"fingerprint"})

    @property
    def reference(self) -> PublicationReference:
        return PublicationReference(id=self.id, fingerprint=self.fingerprint)

    @model_validator(mode="after")
    def bound_selection(self) -> "StoredPolicyEnforcement":
        if (
            self.request.name != self.requirements.runtime.name
            or self.request.expected_requirements_fingerprint != self.requirements.fingerprint
            or (self.request.expected_current is None) != (self.revision == 1)
            or self.request.enabled != (self.source_id is not None)
            or len({signer.user_id for signer in self.signers}) != len(self.signers)
            or len({signer.approval.id for signer in self.signers}) != len(self.signers)
            or (
                self.request.enabled
                and (
                    len(self.signers) < self.requirements.review.minimum_distinct_approvers
                    or any(signer.expires_at <= self.published_at for signer in self.signers)
                )
            )
            or (not self.request.enabled and self.signers)
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Formal selection differs from its source, predecessor or reviewers")
        return self


class PolicyEnforcementSummary(PolicyContract):
    reference: PublicationReference
    revision: int = Field(ge=1)
    enabled: bool = Field(strict=True)
    source: PolicySourceReference | None
    source_fingerprint: str | None
    source_id: UUID | None
    quota_period_basis: QuotaPeriodBasis | None
    previous: PublicationReference | None
    published_by: UUID
    published_at: AwareDatetime
    requirements_fingerprint: str
    runtime_fingerprint: str


def enforcement_summary(value: StoredPolicyEnforcement) -> PolicyEnforcementSummary:
    return PolicyEnforcementSummary(
        reference=value.reference,
        revision=value.revision,
        enabled=value.request.enabled,
        source=value.request.source,
        source_fingerprint=value.request.expected_source_fingerprint,
        source_id=value.source_id,
        quota_period_basis=value.request.quota_period_basis,
        previous=value.request.expected_current,
        published_by=value.published_by,
        published_at=value.published_at,
        requirements_fingerprint=value.requirements.fingerprint,
        runtime_fingerprint=value.requirements.runtime.fingerprint,
    )


class PolicyEnforcementPage(PolicyContract):
    current: PolicyEnforcementSummary | None
    items: tuple[PolicyEnforcementSummary, ...] = Field(max_length=50)
    next_before_revision: int | None


class PolicyEnforcementPreview(PolicyContract):
    query: PolicyEnforcementQuery
    requirements: PolicyEnforcementRequirements
    current: PolicyEnforcementSummary | None
    source_id: UUID | None
    review: PolicyApprovalReview | None
    mutation_performed: Literal[False] = False
