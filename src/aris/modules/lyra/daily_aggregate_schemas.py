"""Explicit aggregate successors; never reconstruct the original detailed day."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_rollup import CoverageBucket, SavedCoverageRollup
from aris.modules.lyra.daily_session_occupancy import DailyRetainedGapTotal
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.session_occupancy import SessionOccupancyRule
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery


class DailySessionAggregate(IntervalContract):
    assessment_scope: Literal["daily_session_aggregate"] = "daily_session_aggregate"
    start_at: AwareDatetime
    end_at: AwareDatetime
    rule: SessionOccupancyRule
    adjacent_context_loaded: bool
    history_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    recorded_microseconds: int = Field(ge=0, strict=True)
    unverified_gap_microseconds: int = Field(ge=0, strict=True)
    retained_totals: tuple[DailyRetainedGapTotal, ...] = Field(max_length=64)
    evidence_state: Literal["partial", "assessed"]

    @model_validator(mode="after")
    def exact_scope(self) -> "DailySessionAggregate":
        if (
            self.start_at >= self.end_at
            or len({(v.gpu_uuid, v.owner_id) for v in self.retained_totals})
            != len(self.retained_totals)
            or self.evidence_state
            != (
                "partial"
                if self.unverified_gap_microseconds or not self.adjacent_context_loaded
                else "assessed"
            )
        ):
            raise ValueError("Daily session aggregate has inconsistent scope or evidence")
        return self

    @property
    def retained_microseconds(self) -> int:
        return sum(value.microseconds for value in self.retained_totals)


class DailyAggregateSuccessor(IntervalContract):
    assessment_scope: Literal["daily_aggregate_successor"] = "daily_aggregate_successor"
    source_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    grain: Literal["day"] = "day"
    query: UsageWindowQuery
    detail_scope: Literal["node"] = "node"
    bucket_coverage: Literal["node_cells"] = "node_cells"
    snapshot_id: UUID
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    view_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    source_prefix_complete: bool
    coverage: Literal["complete", "partial", "unknown"]
    recorded_microseconds: int = Field(ge=0, strict=True)
    verified_usage_microseconds: int = Field(ge=0, strict=True)
    total_usage_microseconds: int | None = Field(ge=0, strict=True)
    buckets: tuple[CoverageBucket, ...] = Field(min_length=1, max_length=1)
    daily_session: DailySessionAggregate | None
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "daily_aggregate_successor", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def fixed_day(self) -> "DailyAggregateSuccessor":
        bucket = self.buckets[0]
        if (
            self.query.owner_id is not None
            or (bucket.start_at, bucket.end_at) != (self.query.start_at, self.query.end_at)
            or self.verified_usage_microseconds
            != sum(row.microseconds for row in bucket.durations if row.state == "recorded")
            or self.verified_usage_microseconds > self.recorded_microseconds
            or self.total_usage_microseconds
            != (self.verified_usage_microseconds if self.coverage == "complete" else None)
            or (
                self.daily_session is not None
                and (
                    (self.daily_session.start_at, self.daily_session.end_at)
                    != (self.query.start_at, self.query.end_at)
                    or self.daily_session.recorded_microseconds != self.recorded_microseconds
                )
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Daily aggregate successor differs from its fixed day")
        return self


DailyRollup = SavedCoverageRollup | DailyAggregateSuccessor


def source_summary_fingerprint(value: DailyRollup) -> str:
    return (
        value.source_summary_fingerprint
        if isinstance(value, DailyAggregateSuccessor)
        else value.fingerprint
    )


def aggregate_daily_rollup(value: SavedCoverageRollup) -> DailyAggregateSuccessor:
    if (
        value.grain != "day"
        or value.detail_scope != "node"
        or value.bucket_coverage != "node_cells"
        or value.query.owner_id is not None
        or len(value.buckets) != 1
        or value.fingerprint != value.content_fingerprint()
    ):
        raise ValueError("Only an exact fixed node day can become an aggregate")
    session = value.daily_session
    aggregate = (
        None
        if session is None
        else DailySessionAggregate(
            **session.model_dump(exclude={"retained_gaps"}),
            retained_totals=session.retained_totals,
            evidence_state="partial"
            if session.unverified_gap_microseconds or not session.adjacent_context_loaded
            else "assessed",
        )
    )
    data = value.model_dump(exclude={"assessment_scope", "daily_session", "fingerprint"})
    data.update(query=value.query, buckets=value.buckets)
    draft = DailyAggregateSuccessor.model_construct(
        **data,
        source_summary_fingerprint=value.fingerprint,
        daily_session=aggregate,
        fingerprint="0" * 64,
    )
    return DailyAggregateSuccessor.model_validate(
        {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
    )


class DailyAggregateRetirement(IntervalContract):
    assessment_scope: Literal["retired_daily_rollup_detail"] = "retired_daily_rollup_detail"
    snapshot_id: UUID
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    scope_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    day_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    aggregate_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_body_bytes: int = Field(gt=0, le=262144, strict=True)
    aggregate_body_bytes: int = Field(gt=0, le=262144, strict=True)
    eligible_at: AwareDatetime
    retired_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "daily_aggregate_retirement", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_fingerprint(self) -> "DailyAggregateRetirement":
        if self.retired_at < self.eligible_at or self.fingerprint != self.content_fingerprint():
            raise ValueError("Daily aggregate retirement fingerprint differs")
        return self


class DailyAggregateMarker(IntervalContract):
    assessment_scope: Literal["retired_daily_rollup_detail"] = "retired_daily_rollup_detail"
    snapshot_id: UUID
    source_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    aggregate_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def aggregate_marker(value: DailyAggregateRetirement) -> str:
    return canonical_trace(
        DailyAggregateMarker(
            snapshot_id=value.snapshot_id,
            source_summary_fingerprint=value.source_summary_fingerprint,
            aggregate_fingerprint=value.aggregate_fingerprint,
            retirement_fingerprint=value.fingerprint,
        )
    )


def aggregate_net_removed_bytes(value: DailyAggregateRetirement) -> int:
    # Negative is possible for a very small original day. Report that truthfully;
    # retiring identifiers is a grain change, not a guaranteed physical saving.
    # Both the original rollup and the retirement row store a marker. Progress,
    # audit and scalar storage are separate from this canonical-body metric.
    return (
        value.original_body_bytes
        - value.aggregate_body_bytes
        - len(canonical_trace(value).encode())
        - 2 * len(aggregate_marker(value).encode())
    )


class DailyAggregateDayReference(IntervalContract):
    day: date
    snapshot_id: UUID
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    aggregate_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class VerifiedDailyAggregateWeek(IntervalContract):
    assessment_scope: Literal["verified_daily_aggregate_week"] = "verified_daily_aggregate_week"
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    report_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan: DerivationRetentionPlan
    week: date
    days: tuple[DailyAggregateDayReference, ...] = Field(min_length=7, max_length=32)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "verified_daily_aggregate_week", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def complete_week(self) -> "VerifiedDailyAggregateWeek":
        if (
            self.week.weekday() != 0
            or len({day.snapshot_id for day in self.days}) != len(self.days)
            or {((day.day - self.week).days) for day in self.days} != set(range(7))
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Verified aggregate sources must cover all seven dates exactly")
        return self
