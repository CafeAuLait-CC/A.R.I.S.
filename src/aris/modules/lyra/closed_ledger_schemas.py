"""Small retained chain boundaries; never replacement ledger interval records."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.contracts import DomainError
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, canonical_ledger, ledger_fingerprint
from aris.modules.lyra.ledger_segment_schemas import LedgerSegmentReference
from aris.modules.lyra.usage_intervals import IntervalContract


def expired_ledger_detail() -> DomainError:
    return DomainError(
        "USAGE_DETAIL_EXPIRED",
        "Interval detail has expired; use the saved daily or weekly summary",
        410,
    )


class ClosedLedgerBoundary(IntervalContract):
    assessment_scope: Literal["closed_ledger_prefix_boundary"] = "closed_ledger_prefix_boundary"
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    week: date
    daily_proof_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_proof_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    sealed_before: AwareDatetime
    segment: LedgerSegmentReference
    event_id: UUID
    first_revision: int = Field(ge=1, le=9223372036854775807)
    minimum_start: AwareDatetime
    maximum_end: AwareDatetime
    previous_boundary_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    closed_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return ledger_fingerprint(
            "closed_ledger_boundary", canonical_ledger(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_boundary(self) -> "ClosedLedgerBoundary":
        if (
            self.segment.head.node_id != self.node_id
            or not 0 < self.first_revision <= self.segment.head.revision
            or self.segment.head.revision - self.first_revision >= 128
            or not self.minimum_start < self.maximum_end <= self.sealed_before <= self.closed_at
            or self.segment.created_at > self.closed_at
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Closed ledger boundary differs from its source range")
        return self

    def require_retained(self, start_at: datetime) -> None:
        if start_at < self.sealed_before:
            raise expired_ledger_detail()


class ClosedSegmentMarker(IntervalContract):
    assessment_scope: Literal["closed_ledger_segment"] = "closed_ledger_segment"
    boundary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    node_id: str
    segment_id: UUID


class ClosedLedgerSourceProof(IntervalContract):
    node_id: str
    work_id: UUID
    daily_proof_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    checked_through: UsageLedgerHead
    checks: tuple[CapturedLedgerCheck, ...] = Field(min_length=7, max_length=7)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return ledger_fingerprint(
            "closed_ledger_source_proof", canonical_ledger(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def unchanged_days(self) -> "ClosedLedgerSourceProof":
        if (
            self.node_id != self.checked_through.node_id
            or any(
                not c.sources_unchanged
                or not c.anchor_unchanged
                or c.node_id != self.node_id
                or c.checked_through != self.checked_through
                for c in self.checks
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Closed ledger source proof has changed days")
        return self


class ClosedLedgerWeekReceipt(IntervalContract):
    assessment_scope: Literal["closed_ledger_week_receipt"] = "closed_ledger_week_receipt"
    work_id: UUID
    node_id: str
    week: date
    daily_proof_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_proof_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    covered_since: AwareDatetime
    sealed_before: AwareDatetime
    through_revision: int = Field(ge=0)
    recording_revision: int = Field(ge=0)
    retired_entries: int = Field(ge=0)
    retired_operations: int = Field(ge=0)
    retired_segments: int = Field(ge=0)
    prior_receipt_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    completed_at: AwareDatetime

    @property
    def fingerprint(self) -> str:
        return ledger_fingerprint("closed_ledger_week_receipt", canonical_ledger(self))


def closed_segment_marker(value: ClosedLedgerBoundary) -> str:
    return canonical_ledger(
        ClosedSegmentMarker(
            boundary_fingerprint=value.fingerprint,
            node_id=value.node_id,
            segment_id=value.segment.id,
        )
    )
