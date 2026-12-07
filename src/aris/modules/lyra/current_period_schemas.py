"""Fixed consolidated current-week evidence, with missing time kept explicit."""

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.recorded_usage import MICROSECOND
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery


class CurrentPeriodCoverageRequest(IntervalContract):
    query: UsageWindowQuery
    configuration: ProcessingCoverageConfiguration
    daily_snapshot_ids: tuple[UUID, ...] = Field(max_length=6)
    ledger_anchor: UsageLedgerHead | None = None

    @model_validator(mode="after")
    def current_calendar_week(self) -> "CurrentPeriodCoverageRequest":
        query = self.query
        zone = ZoneInfo(query.timezone)
        first, current = (
            query.start_at.astimezone(zone).date(),
            query.end_at.astimezone(zone).date(),
        )
        bounds = calendar_boundaries(first, first + timedelta(days=6), query.timezone)
        if (
            first.weekday() != 0
            or query.start_at != bounds[0]
            or query.end_at >= bounds[-1]
            or query.owner_id is not None
            or query.node_id != self.configuration.trace.node_id
            or self.configuration.method != "indexed_sampled_residency_edges"
            or len(self.daily_snapshot_ids) != (current - first).days
            or len(set(self.daily_snapshot_ids)) != len(self.daily_snapshot_ids)
            or (self.ledger_anchor is not None and self.ledger_anchor.node_id != query.node_id)
        ):
            raise ValueError("Current coverage requires its explicit natural-week daily sources")
        return self

    def periods(self) -> tuple[tuple[datetime, datetime], ...]:
        first = self.query.start_at.astimezone(ZoneInfo(self.query.timezone)).date()
        bounds = calendar_boundaries(first, first + timedelta(days=6), self.query.timezone)
        return tuple(
            (start, min(end, self.query.end_at))
            for start, end in zip(bounds, bounds[1:], strict=False)
            if start < self.query.end_at
        )


class CurrentCoveragePart(IntervalContract):
    start_at: AwareDatetime
    end_at: AwareDatetime
    source: Literal["saved_day", "current_day"]
    source_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    processed_until: AwareDatetime
    own_verified_microseconds: int | None = Field(ge=0, strict=True)
    known_gpu_microseconds: int = Field(ge=0, strict=True)
    unknown_gpu_microseconds: int = Field(ge=0, strict=True)
    uncovered_gpu_microseconds: int = Field(ge=0, strict=True)
    pending_gpu_microseconds: int = Field(ge=0, strict=True)
    requires_review: bool = Field(strict=True)
    own_verified_retained_gap_microseconds: int | None = Field(default=None, ge=0, strict=True)
    gap_assessment_complete: bool | None = Field(default=None, strict=True)
    session_evidence_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    unverified_short_gap_microseconds: int | None = Field(default=None, ge=0, strict=True)
    session_boundary_uncertainty_gpu_microseconds: int | None = Field(
        default=None, ge=0, strict=True
    )

    @model_validator(mode="after")
    def source_and_time(self) -> "CurrentCoveragePart":
        if (
            not self.start_at <= self.processed_until <= self.end_at
            or self.start_at >= self.end_at
            or (self.source_fingerprint is None) != (self.own_verified_microseconds is None)
            or (
                self.source_fingerprint is None
                and (
                    self.processed_until != self.start_at
                    or self.known_gpu_microseconds
                    or self.unknown_gpu_microseconds
                    or self.uncovered_gpu_microseconds
                )
            )
            or (self.own_verified_retained_gap_microseconds is None)
            != (self.gap_assessment_complete is None)
            or (self.own_verified_retained_gap_microseconds is None)
            != (self.session_evidence_fingerprint is None)
            or (self.source_fingerprint is None and self.session_evidence_fingerprint is not None)
            or (self.unverified_short_gap_microseconds is None)
            != (self.session_boundary_uncertainty_gpu_microseconds is None)
            or (
                self.unverified_short_gap_microseconds is not None
                and self.session_evidence_fingerprint is None
            )
            or (
                self.own_verified_microseconds is not None
                and self.own_verified_microseconds
                > self.known_gpu_microseconds + self.unknown_gpu_microseconds
            )
        ):
            raise ValueError("Current coverage part differs from its captured source boundary")
        return self


class CurrentPeriodCoverage(IntervalContract):
    assessment_scope: Literal["captured_current_period_coverage"] = (
        "captured_current_period_coverage"
    )
    quota_usage_available: Literal[False] = False
    current_identity_applied: Literal[False] = False
    verified_short_gaps_included: bool = Field(default=False, strict=True)
    session_evidence_state: Literal["not_assessed", "partial", "assessed"] = "not_assessed"
    own_verified_retained_gap_microseconds: int | None = Field(default=None, ge=0, strict=True)
    own_verified_session_microseconds: int | None = Field(default=None, ge=0, strict=True)
    query: UsageWindowQuery
    configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    gpu_count: int = Field(ge=1, le=128, strict=True)
    parts: tuple[CurrentCoveragePart, ...] = Field(min_length=1, max_length=7)
    ledger_check: CapturedLedgerCheck | None = None
    own_verified_microseconds: int | None = Field(ge=0, strict=True)
    known_gpu_microseconds: int = Field(ge=0, strict=True)
    unknown_gpu_microseconds: int = Field(ge=0, strict=True)
    uncovered_gpu_microseconds: int = Field(ge=0, strict=True)
    pending_gpu_microseconds: int = Field(ge=0, strict=True)
    requires_review: bool = Field(strict=True)
    read_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "current_period_coverage", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_partition(self) -> "CurrentPeriodCoverage":
        position = self.query.start_at
        amounts = []
        gaps = []
        for part in self.parts:
            if part.start_at != position or part.end_at > self.query.end_at:
                raise ValueError("Current period parts must partition the selected time")
            position = part.end_at
            if sum(
                getattr(part, name)
                for name in (
                    "known_gpu_microseconds",
                    "unknown_gpu_microseconds",
                    "uncovered_gpu_microseconds",
                    "pending_gpu_microseconds",
                )
            ) != self.gpu_count * ((part.end_at - part.start_at) // MICROSECOND):
                raise ValueError("Current period part has an incomplete GPU time partition")
            if part.own_verified_microseconds is not None:
                amounts.append(part.own_verified_microseconds)
            if part.own_verified_retained_gap_microseconds is not None:
                gaps.append(part.own_verified_retained_gap_microseconds)
                if (
                    part.own_verified_microseconds or 0
                ) + part.own_verified_retained_gap_microseconds > self.gpu_count * (
                    (part.processed_until - part.start_at) // MICROSECOND
                ):
                    raise ValueError("Own session evidence exceeds the captured GPU time")
            captured = self.gpu_count * ((part.processed_until - part.start_at) // MICROSECOND)
            if any(
                amount is not None and amount > captured
                for amount in (
                    part.unverified_short_gap_microseconds,
                    part.session_boundary_uncertainty_gpu_microseconds,
                )
            ):
                raise ValueError("Session uncertainty exceeds the captured GPU time")
        if (
            self.query.owner_id is None
            or position != self.query.end_at
            or self.query.end_at > self.read_at
            or self.own_verified_microseconds != (sum(amounts) if amounts else None)
            or self.own_verified_retained_gap_microseconds != (sum(gaps) if gaps else None)
            or self.verified_short_gaps_included != bool(gaps)
            or self.own_verified_session_microseconds
            != (sum(amounts) + sum(gaps) if amounts and gaps else None)
            or self.session_evidence_state
            != (
                "not_assessed"
                if not gaps
                else "assessed"
                if all(part.gap_assessment_complete is True for part in self.parts)
                else "partial"
            )
            or any(
                getattr(self, name) != sum(getattr(part, name) for part in self.parts)
                for name in (
                    "known_gpu_microseconds",
                    "unknown_gpu_microseconds",
                    "uncovered_gpu_microseconds",
                    "pending_gpu_microseconds",
                )
            )
            or self.requires_review != any(part.requires_review for part in self.parts)
            or (
                self.ledger_check is not None
                and (
                    self.ledger_check.node_id != self.query.node_id
                    or self.ledger_check.configuration_fingerprint != self.configuration_fingerprint
                    or (self.ledger_check.start_at, self.ledger_check.end_at)
                    != (self.query.start_at, self.query.end_at)
                )
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Current period totals differ from their fixed own evidence")
        return self
