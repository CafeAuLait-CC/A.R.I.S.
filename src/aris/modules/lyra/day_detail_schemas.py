"""An exact, leased maintenance operation; no client-supplied usage facts."""

from datetime import date, datetime, time, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class DayDetailMaintenanceContext(IntervalContract):
    request_id: str = Field(min_length=1, max_length=256)
    lease_token: UUID


class DayDetailTarget(IntervalContract):
    work_id: UUID
    node_id: str = Field(min_length=1, max_length=128)
    week: date
    timezone: str = Field(min_length=1, max_length=128)
    build_plan_id: UUID
    snapshot_id: UUID
    expected_snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_rollup_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_report_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("timezone")
    @classmethod
    def calendar_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Detail retention requires an IANA calendar timezone") from None
        return value

    @model_validator(mode="after")
    def monday_week(self) -> "DayDetailTarget":
        if (
            self.week.weekday() != 0
            or self.week > date.max - timedelta(weeks=53)
            or len(canonical_trace(self).encode()) > 4096
        ):
            raise ValueError("Daily detail retirement requires one bounded Monday week")
        return self


class RetireDayDetail(DayDetailTarget):
    id: UUID
    keep_complete_weeks: int = Field(ge=1, le=52, strict=True)
    expected_provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def eligible_at(self) -> datetime:
        return datetime.combine(
            self.week + timedelta(weeks=self.keep_complete_weeks + 1),
            time.min,
            ZoneInfo(self.timezone),
        )

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("day_detail_retirement_request", canonical_trace(self))


class DayDetailTombstone(IntervalContract):
    assessment_scope: Literal["retired_day_detail"] = "retired_day_detail"
    snapshot_id: UUID
    retirement_id: UUID
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def detail_tombstone(request: RetireDayDetail) -> str:
    return canonical_trace(
        DayDetailTombstone(
            snapshot_id=request.snapshot_id,
            retirement_id=request.id,
            provenance_fingerprint=request.expected_provenance_fingerprint,
        )
    )


class DayDetailRetirementReceipt(IntervalContract):
    assessment_scope: Literal["retired_fixed_day_detail"] = "retired_fixed_day_detail"
    request: RetireDayDetail
    authorizing_lease: UUID
    retired_at: AwareDatetime
    original_canonical_bytes: int = Field(ge=1, le=8388608)
    replacement_canonical_bytes: int = Field(ge=1, le=1024)
    metadata_preserved: Literal[True] = True
    summary_preserved: Literal[True] = True
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "day_detail_retirement_receipt", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact(self) -> "DayDetailRetirementReceipt":
        if (
            self.retired_at < self.request.eligible_at
            or self.replacement_canonical_bytes != len(detail_tombstone(self.request).encode())
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Day detail receipt differs from its exact expiry operation")
        return self


class DayDetailRetirementResult(IntervalContract):
    receipt: DayDetailRetirementReceipt
    duplicate: bool = Field(strict=True)
