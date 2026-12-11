"""Assemble historical shared-residency reports from seven selected days; no ledger writes."""

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_rollup import CoverageDuration
from aris.modules.lyra.daily_aggregate_schemas import DailyRollup
from aris.modules.lyra.sampling_coverage import NodeSamplingCoverage, sampling_coverage
from aris.modules.lyra.shared_day_revision import MAX_DAY_EVIDENCE, Digest, SharedDayRevision
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.weekly_from_daily import (
    WeeklyFromDailyQuery,
    WeeklySourceDay,
    weekly_from_daily,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import DailyCoveragePeriodResult
from aris.modules.nova.report_correction_schemas import (
    ReportVersionReference,
    StoredReportPublication,
)
from aris.modules.nova.report_selection import SelectedCoverageReport, checked_report_selection


class SharedWeekDay(IntervalContract):
    selected: WeeklySourceDay
    revision_fingerprint: Digest | None
    evidence_fingerprints: tuple[Digest, ...] = Field(default=(), max_length=MAX_DAY_EVIDENCE)
    coverage: Literal["complete", "partial", "unknown"]
    durations: tuple[CoverageDuration, ...] = Field(max_length=24576)


class SharedWeekProjection(IntervalContract):
    assessment_scope: Literal["historical_shared_week_projection"] = (
        "historical_shared_week_projection"
    )
    quota_usage_available: Literal[False] = False
    original: ReportVersionReference
    selected: ReportVersionReference
    selected_report_fingerprint: Digest
    selected_recorded_microseconds: int = Field(ge=0)
    query: WeeklyFromDailyQuery
    days: tuple[SharedWeekDay, ...] = Field(min_length=7, max_length=7)
    fingerprint: Digest

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "historical_shared_week_projection", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact(self) -> "SharedWeekProjection":
        if (
            not any(day.revision_fingerprint is not None for day in self.days)
            or any(
                day.selected.day != self.query.week + timedelta(days=index)
                for index, day in enumerate(self.days)
            )
            or len({day.selected.snapshot_id for day in self.days}) != 7
            or any(
                (day.revision_fingerprint is None) != (not day.evidence_fingerprints)
                for day in self.days
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError(
                "Weekly shared-residency projection differs from its seven source days"
            )
        return self


def compose_shared_week(
    *,
    selection: SelectedCoverageReport,
    expected: ReportVersionReference,
    days: tuple[DailyRollup, ...],
    revisions: tuple[SharedDayRevision, ...],
    as_of: datetime,
    previous: SharedWeekProjection | None = None,
) -> SharedWeekProjection:
    """Recheck the seven selected daily sources and each trusted retained revision."""
    if len(days) != 7 or not 1 <= len(revisions) <= 7:
        raise ValueError("A shared report needs seven daily rollups and one to seven revised days")
    original = DailyCoveragePeriodResult.model_validate_json(selection.original.model_dump_json())
    published = (
        StoredReportPublication.model_validate_json(selection.publication.model_dump_json())
        if selection.publication
        else None
    )
    selection = checked_report_selection(original, published, now=as_of)
    report = selection.report
    week_dates = tuple(report.query.week + timedelta(days=index) for index in range(7))
    if (
        original.created_at > as_of
        or tuple(day.day for day in original.report.days) != week_dates
        or len({day.snapshot_id for day in original.report.days}) != 7
        or expected != ReportVersionReference(id=selection.id, fingerprint=selection.fingerprint)
        or weekly_from_daily(report.query, days) != report
    ):
        raise ValueError("Weekly source selection differs from its seven exact daily rollups")
    revised = {value.selected.day: value for value in revisions}
    original_days = {value.day: value for value in original.report.days}
    if len(revised) != len(revisions) or not revised.keys() <= original_days.keys():
        raise ValueError("Select each revised date once in the original week")
    by_snapshot = {day.snapshot_id: day for day in days}
    if previous is not None and (
        previous.fingerprint != previous.content_fingerprint()
        or previous.selected != expected
        or previous.selected_report_fingerprint != report.fingerprint
        or any(
            day.evidence_fingerprints
            and (
                day.selected.day not in revised
                or not set(day.evidence_fingerprints).issubset(
                    revised[day.selected.day].evidence_fingerprints
                )
            )
            for day in previous.days
        )
    ):
        raise ValueError("Keep the previously selected shared sources for all seven days")
    kept = []
    for day in report.days:
        base = by_snapshot[day.snapshot_id]
        changed = revised.get(day.day)
        if changed is None:
            kept.append(
                SharedWeekDay(
                    selected=day,
                    revision_fingerprint=None,
                    coverage=day.coverage,
                    durations=base.buckets[0].durations,
                )
            )
            continue
        changed = SharedDayRevision.model_validate_json(changed.model_dump_json())
        orig = original_days[day.day]
        if (
            changed.node_id != report.query.node_id
            or changed.selected != day
            or (changed.original.snapshot_id, changed.original.snapshot_fingerprint)
            != (orig.snapshot_id, orig.snapshot_fingerprint)
            or (
                changed.selected_recorded_microseconds,
                changed.selected_verified_microseconds,
                changed.source_prefix_complete,
            )
            != (
                base.recorded_microseconds,
                base.verified_usage_microseconds,
                base.source_prefix_complete,
            )
        ):
            raise ValueError("Shared residency revision differs from the selected reporting day")
        kept.append(
            SharedWeekDay(
                selected=day,
                revision_fingerprint=changed.fingerprint,
                evidence_fingerprints=changed.evidence_fingerprints,
                coverage=changed.coverage,
                durations=changed.durations,
            )
        )
    draft = SharedWeekProjection.model_construct(
        original=ReportVersionReference(id=original.id, fingerprint=original.fingerprint),
        selected=expected,
        selected_report_fingerprint=report.fingerprint,
        selected_recorded_microseconds=report.recorded_microseconds,
        query=report.query,
        days=tuple(kept),
        fingerprint="0" * 64,
    )
    return SharedWeekProjection.model_validate(
        {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
    )


class ScopedSharedDayUsage(IntervalContract):
    day: date
    coverage: Literal["complete", "partial", "unknown"]
    verified_microseconds: int = Field(ge=0)


class ScopedSharedWeekUsage(IntervalContract):
    scope: Literal["mine", "node"]
    query: WeeklyFromDailyQuery
    original: ReportVersionReference
    selected: ReportVersionReference
    projection_fingerprint: Digest
    selected_node_recorded_microseconds: int | None = Field(
        default=None, ge=0, exclude_if=lambda v: v is None
    )
    node_sampling: NodeSamplingCoverage | None = Field(default=None, exclude_if=lambda v: v is None)
    selected_verified_microseconds: int = Field(ge=0)
    verified_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    days: tuple[ScopedSharedDayUsage, ...] = Field(min_length=7, max_length=7)


def shared_week_usage_in_transaction(
    db: Session,
    reader: CoverageScheduleReader,
    actor: ActorContext,
    *,
    projection: SharedWeekProjection,
    scope: Literal["mine", "node"],
) -> ScopedSharedWeekUsage:
    """Project trusted retained sources to the actual viewer, never a caller-selected member."""
    if scope not in {"mine", "node"}:
        raise DomainError("VALIDATION_ERROR", "Unknown report scope", 422)
    actor = ActorContext.model_validate(actor.model_dump())
    secured = reader.report_in_transaction(
        db, actor, projection.original.id, node_id=projection.query.node_id, mode=scope
    )
    if secured.version is None:
        raise DomainError("CONFLICT", "Weekly report is missing its selection", 409)
    current = secured.version.reference or secured.original
    if (
        projection.content_fingerprint() != projection.fingerprint
        or secured.original != projection.original
        or current != projection.selected
        or secured.week != projection.query.week
        or secured.timezone != projection.query.timezone
    ):
        raise DomainError("CONFLICT", "Shared usage belongs to a different report selection", 409)
    items = tuple(
        ScopedSharedDayUsage(
            day=day.selected.day,
            coverage=day.coverage,
            verified_microseconds=sum(
                row.microseconds
                for row in day.durations
                if (
                    row.state == "recorded"
                    if scope == "node"
                    else actor.actor_id in row.credited_owner_ids
                )
            ),
        )
        for day in projection.days
    )
    verified = sum(item.verified_microseconds for item in items)
    reader.require_report_in_transaction(db, actor, projection.query.node_id, scope)
    return ScopedSharedWeekUsage(
        scope=scope,
        query=projection.query,
        original=projection.original,
        selected=projection.selected,
        projection_fingerprint=projection.fingerprint,
        selected_node_recorded_microseconds=projection.selected_recorded_microseconds
        if scope == "node"
        else None,
        node_sampling=sampling_coverage(
            tuple(row for day in projection.days for row in day.durations)
        )
        if scope == "node"
        else None,
        selected_verified_microseconds=secured.verified_usage_microseconds,
        verified_microseconds=verified,
        total_usage_microseconds=verified if all(d.coverage == "complete" for d in items) else None,
        days=items,
    )
