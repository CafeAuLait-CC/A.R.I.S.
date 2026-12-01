"""A compact original-success receipt, never replacement measurement evidence."""

from datetime import date, datetime, time, timedelta
from typing import Literal
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.derivation_provenance import DerivationProvenance
from aris.modules.lyra.stable_window_recording_schemas import StableWindowRecordingReceipt
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class DerivationRetentionPlan(IntervalContract):
    plan_id: UUID
    definition_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source: UsageArchiveHeadQuery
    timezone: str = Field(min_length=1, max_length=128)
    keep_complete_weeks: int = Field(default=1, ge=1, le=52, strict=True)

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("derivation_retention_plan_v1", canonical_trace(self))

    @model_validator(mode="after")
    def valid_calendar(self) -> "DerivationRetentionPlan":
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Derivation retention requires an IANA timezone") from None
        return self

    def eligible_at(self, week: date) -> datetime:
        return datetime.combine(
            week + timedelta(weeks=self.keep_complete_weeks + 1),
            time.min,
            ZoneInfo(self.timezone),
        )


class DerivationRetirement(IntervalContract):
    assessment_scope: Literal["retired_derivation_artifact"] = "retired_derivation_artifact"
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    week: date
    timezone: str = Field(min_length=1, max_length=128)
    keep_complete_weeks: int = Field(ge=1, le=52, strict=True)
    provenance: DerivationProvenance
    recording: StableWindowRecordingReceipt
    entry_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    retired_at: AwareDatetime
    original_canonical_bytes: int = Field(ge=1, le=4456448, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def id(self) -> UUID:
        return uuid5(self.work_id, "derivation/" + str(self.provenance.id))

    @property
    def eligible_at(self) -> datetime:
        return datetime.combine(
            self.week + timedelta(weeks=self.keep_complete_weeks + 1),
            time.min,
            ZoneInfo(self.timezone),
        )

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "derivation_retirement", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def original_success(self) -> "DerivationRetirement":
        p, r = self.provenance, self.recording
        start = datetime.combine(self.week, time.min, ZoneInfo(self.timezone))
        end = datetime.combine(self.week + timedelta(weeks=1), time.min, ZoneInfo(self.timezone))
        if (
            self.week.weekday() != 0
            or r.duplicate
            or r.request.derivation_id != p.id
            or r.derivation_result_fingerprint != p.receipt.result_fingerprint
            or r.ledger.head.node_id != p.node_id
            or self.retired_at < max(self.eligible_at, p.receipt.created_at)
            or not start <= p.as_of < end - timedelta(seconds=60)
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 12288
        ):
            raise ValueError("Retired derivation differs from its original bound success")
        return self


def derivation_tombstone(value: DerivationRetirement) -> str:
    return canonical_trace(
        DerivationTombstone(
            derivation_id=value.provenance.id,
            retirement_id=value.id,
            provenance_fingerprint=value.provenance.fingerprint,
        )
    )


class DerivationTombstone(IntervalContract):
    assessment_scope: Literal["retired_derivation_artifact"] = "retired_derivation_artifact"
    derivation_id: UUID
    retirement_id: UUID
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
