"""Current source projection for usage reads; no draft or signer content."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from aris.modules.nova.policy_catalog_schemas import PolicySourceReference
from aris.modules.nova.policy_publication_schemas import (
    PolicyPublicationSummary,
    PublicationReference,
)
from aris.modules.nova.policy_schemas import PolicyContract


class EnforcedUsageSelection(PolicyContract):
    mode: Literal["enforced"] = "enforced"
    reference: PublicationReference
    revision: int = Field(ge=1)
    source: PolicySourceReference
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_id: UUID
    published_at: AwareDatetime


UsageSelection = PolicyPublicationSummary | EnforcedUsageSelection


class UsageSelectionPage(PolicyContract):
    current: UsageSelection | None
    items: tuple[UsageSelection, ...] = ()
    next_before_revision: None = None
