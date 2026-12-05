"""Read-only original entry recovery checks expose bindings and byte counts only."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.ledger_entry_provenance import LedgerEntryReuse
from aris.modules.lyra.usage_intervals import IntervalContract


class InspectLedgerEntryReuse(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    limit: int = Field(default=16, ge=1, le=16, strict=True)
    after_revision: int | None = Field(default=None, ge=1, le=9223372036854775807, strict=True)


class IndexedEntryReuse(LedgerEntryReuse):
    revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    segment_id: UUID
    segment_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class LedgerEntryReusePage(IntervalContract):
    assessment_scope: Literal["ledger_entry_index_reuse_page"] = "ledger_entry_index_reuse_page"
    read_only: Literal[True] = True
    deletion_enabled: Literal[False] = False
    query: InspectLedgerEntryReuse
    read_at: AwareDatetime
    entries: tuple[IndexedEntryReuse, ...] = Field(max_length=16)
    original_body_bytes: int = Field(ge=0, le=262144, strict=True)
    next_revision: int | None = Field(default=None, ge=1, le=9223372036854775807, strict=True)

    @model_validator(mode="after")
    def exact_page(self) -> "LedgerEntryReusePage":
        revisions = tuple(entry.revision for entry in self.entries)
        if (
            len(self.entries) > self.query.limit
            or len({entry.entry_id for entry in self.entries}) != len(self.entries)
            or len(set(revisions)) != len(revisions)
            or revisions != tuple(sorted(revisions))
            or any(revision <= (self.query.after_revision or 0) for revision in revisions)
            or self.original_body_bytes != sum(entry.original_body_bytes for entry in self.entries)
            or (
                self.next_revision is not None
                and (len(self.entries) != self.query.limit or self.next_revision != revisions[-1])
            )
        ):
            raise ValueError("Entry reuse page differs from its original ordered entries")
        return self
