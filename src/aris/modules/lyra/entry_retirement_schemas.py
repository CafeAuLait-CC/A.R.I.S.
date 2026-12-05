"""A small link to an already retained original success; no new measurement evidence."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.ledger_schemas import canonical_ledger, ledger_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class LedgerEntryRetirement(IntervalContract):
    assessment_scope: Literal["retired_ledger_measurement"] = "retired_ledger_measurement"
    entry_id: UUID
    work_id: UUID
    derivation_id: UUID
    derivation_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    retired_at: AwareDatetime
    segment_id: UUID
    segment_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    posting_configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    original_body_bytes: int = Field(ge=1, le=65536, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return ledger_fingerprint(
            "entry_retirement", canonical_ledger(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_link(self) -> "LedgerEntryRetirement":
        if self.fingerprint != self.content_fingerprint():
            raise ValueError("Retired entry differs from its exact original-success link")
        return self


class LedgerEntryTombstone(IntervalContract):
    assessment_scope: Literal["retired_ledger_measurement"] = "retired_ledger_measurement"
    entry_id: UUID
    retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def entry_tombstone(value: LedgerEntryRetirement) -> str:
    return canonical_ledger(
        LedgerEntryTombstone(entry_id=value.entry_id, retirement_fingerprint=value.fingerprint)
    )


def entry_removed_body_bytes(value: LedgerEntryRetirement) -> int:
    # Both the original row marker and the retirement row marker are counted.
    # The writer also subtracts any newly saved shared configuration body.
    # Scalar/FK/index overhead and physical vacuum are not measured here.
    return value.original_body_bytes - 2 * len(entry_tombstone(value).encode())
