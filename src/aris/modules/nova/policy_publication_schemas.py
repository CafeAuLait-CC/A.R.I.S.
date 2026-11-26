"""A confirmed shadow selection is separate from enforcing reservation rules."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.modules.nova.policy_approval_review_schemas import (
    PolicyApprovalReview,
    PolicyApprovalReviewRequirements,
)
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference, RecordPolicyDraft
from aris.modules.nova.policy_material_schemas import ImplementationReference
from aris.modules.nova.policy_schemas import PolicyContract

MAX_PUBLICATION_BYTES = 65536


class PolicyPublicationRequirements(PolicyContract):
    review: PolicyApprovalReviewRequirements
    implementation_ref: ImplementationReference
    mode: Literal["shadow"]
    existing_reservations: Literal["unchanged"]

    @property
    def fingerprint(self) -> str:
        return approval_fingerprint("publication_requirements", self)


class PublicationReference(PolicyContract):
    id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class PolicyPublicationQuery(PolicyContract):
    source: PolicySourceReference
    expected_source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_requirements_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_current: PublicationReference | None
    rollback_to: PublicationReference | None = None


class PublishPolicy(PolicyPublicationQuery):
    expected_review_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=256, repr=False)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str) -> str:
        return RecordPolicyDraft.nonblank_reason(value)


class PublicationSigner(PolicyContract):
    approval: PublicationReference
    user_id: UUID
    expires_at: AwareDatetime


class PolicyPublicationPreview(PolicyContract):
    query: PolicyPublicationQuery
    source_id: UUID
    requirements: PolicyPublicationRequirements
    review: PolicyApprovalReview
    enforcement_performed: Literal[False] = False
    publication_performed: Literal[False] = False


class StoredPolicyPublication(PolicyContract):
    id: UUID
    revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    request: PublishPolicy
    source_id: UUID
    requirements: PolicyPublicationRequirements
    published_by: UUID
    command_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    published_at: AwareDatetime
    signers: tuple[PublicationSigner, ...] = Field(min_length=1, max_length=128)
    enforcement_performed: Literal[False] = False
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("published_at")
    @classmethod
    def utc_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def bound_selection(self) -> "StoredPolicyPublication":
        if (
            self.request.expected_requirements_fingerprint != self.requirements.fingerprint
            or (self.request.expected_current is None) != (self.revision == 1)
            or (self.request.rollback_to is not None and self.request.expected_current is None)
            or len({item.user_id for item in self.signers}) != len(self.signers)
            or len({item.approval.id for item in self.signers}) != len(self.signers)
            or len(self.signers) < self.requirements.review.minimum_distinct_approvers
            or any(item.expires_at <= self.published_at for item in self.signers)
            or self.fingerprint != publication_fingerprint(self)
        ):
            raise ValueError("publication differs from its exact source, predecessor or signers")
        return self

    @property
    def reference(self) -> PublicationReference:
        return PublicationReference(id=self.id, fingerprint=self.fingerprint)


def publication_fingerprint(value: StoredPolicyPublication) -> str:
    return approval_fingerprint("publication_record", value, exclude={"fingerprint"})


class PolicyPublicationSummary(PolicyContract):
    reference: PublicationReference
    revision: int = Field(ge=1)
    source: PolicySourceReference
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_id: UUID
    mode: Literal["shadow"] = "shadow"
    action: Literal["publish", "rollback"]
    previous: PublicationReference | None
    published_by: UUID
    published_at: AwareDatetime
    enforcement_performed: Literal[False] = False


class PolicyPublicationPage(PolicyContract):
    current: PolicyPublicationSummary | None
    items: tuple[PolicyPublicationSummary, ...] = Field(max_length=50)
    next_before_revision: int | None


def publication_summary(value: StoredPolicyPublication) -> PolicyPublicationSummary:
    return PolicyPublicationSummary(
        reference=value.reference,
        revision=value.revision,
        source=value.request.source,
        source_fingerprint=value.request.expected_source_fingerprint,
        source_id=value.source_id,
        action="rollback" if value.request.rollback_to else "publish",
        previous=value.request.expected_current,
        published_by=value.published_by,
        published_at=value.published_at,
    )
