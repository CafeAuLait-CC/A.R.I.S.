"""One confirmed administrator edit, separate from historical endorsements."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementRuntime
from aris.modules.nova.policy_enforcement_support import supported_idle_reclaim
from aris.modules.nova.policy_publication_schemas import PublicationReference
from aris.modules.nova.policy_schemas import (
    GpuAllocationPolicy,
    IdleReclaim,
    NodeQuotaLimit,
    PolicyContract,
    PolicyName,
    ReservationRules,
)

MAX_QUOTA_SETTINGS_BYTES = 65536


class QuotaSettingsValues(PolicyContract):
    limits: tuple[NodeQuotaLimit, ...] = Field(min_length=1, max_length=8)
    reservation: ReservationRules
    # Preserve the original canonical bytes and fingerprints of older changes.
    idle_reclaim: IdleReclaim | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("idle_reclaim")
    @classmethod
    def safe_idle_reclaim(cls, value: IdleReclaim | None) -> IdleReclaim:
        if value is None or not supported_idle_reclaim(value):
            raise ValueError("Idle release requires 0% utilization and 1–120 whole minutes")
        return value

    @model_validator(mode="after")
    def unique_sorted_nodes(self) -> "QuotaSettingsValues":
        nodes = tuple(row.node_id for row in self.limits)
        if nodes != tuple(sorted(set(nodes))):
            raise ValueError("Quota settings require sorted distinct nodes")
        return self


class UpdateQuotaSettings(PolicyContract):
    name: PolicyName
    expected_current: PublicationReference
    expected_runtime_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_catalog_version: int = Field(ge=1, lt=2147483647, strict=True)
    values: QuotaSettingsValues


class QuotaSettingsQuery(PolicyContract):
    name: PolicyName


class QuotaSettingsHistoryQuery(QuotaSettingsQuery):
    before_revision: int | None = Field(default=None, ge=1, strict=True)
    limit: int = Field(default=10, ge=1, le=20, strict=True)


class QuotaSettingsSnapshot(PolicyContract):
    name: PolicyName
    current: PublicationReference
    source: GpuAllocationPolicy
    effective_idle_reclaim: IdleReclaim
    runtime_fingerprint: str
    latest_catalog_version: int
    changed_at: AwareDatetime
    can_edit: bool
    needs_runtime_update: bool


class QuotaSettingsPreview(PolicyContract):
    request: UpdateQuotaSettings
    before: QuotaSettingsValues
    changed: bool
    new_source_version: int
    mutation_performed: Literal[False] = False


class DirectQuotaRuntime(PolicyContract):
    runtime: PolicyEnforcementRuntime


class DirectQuotaSelection(PolicyContract):
    enabled: Literal[True] = True
    source: PolicySourceReference
    expected_source_fingerprint: str
    quota_period_basis: Literal["reservation_start_week"] = "reservation_start_week"


class StoredQuotaSettings(PolicyContract):
    authorization: Literal["confirmed_administrator"] = "confirmed_administrator"
    id: UUID
    namespace: IdentityNamespace
    revision: int = Field(ge=2, le=9223372036854775807, strict=True)
    change: UpdateQuotaSettings
    source: PolicySourceReference
    source_id: UUID
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    runtime: PolicyEnforcementRuntime
    legacy_anchor: PublicationReference
    previous_settings_id: UUID | None
    published_by: UUID
    command_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    published_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("published_at")
    @classmethod
    def utc_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    def content_fingerprint(self) -> str:
        return approval_fingerprint("direct_quota_settings", self, exclude={"fingerprint"})

    @model_validator(mode="after")
    def exact_binding(self) -> "StoredQuotaSettings":
        previous = self.change.expected_current.id
        if (
            self.namespace != self.runtime.namespace
            or self.source.name != self.change.name
            or self.change.name != self.runtime.name
            or self.source.version != self.change.expected_catalog_version + 1
            or self.change.expected_runtime_fingerprint != self.runtime.fingerprint
            or previous != (self.previous_settings_id or self.legacy_anchor.id)
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Quota settings differ from their confirmed source and predecessor")
        return self

    @property
    def reference(self) -> PublicationReference:
        return PublicationReference(id=self.id, fingerprint=self.fingerprint)

    @property
    def requirements(self) -> DirectQuotaRuntime:
        return DirectQuotaRuntime(runtime=self.runtime)

    @property
    def request(self) -> DirectQuotaSelection:
        return DirectQuotaSelection(
            source=self.source, expected_source_fingerprint=self.source_fingerprint
        )


class QuotaSettingsHistoryItem(PolicyContract):
    reference: PublicationReference
    revision: int
    published_at: AwareDatetime
    enabled: bool
    action: Literal["settings_saved", "legacy_selection"]


class QuotaSettingsHistory(PolicyContract):
    items: tuple[QuotaSettingsHistoryItem, ...]
    next_before_revision: int | None
