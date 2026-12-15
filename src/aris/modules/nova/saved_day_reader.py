"""Select one retained calendar day without rebuilding it or reading interval bodies."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.saved_daily_summary import SavedDailySummary, SavedDailySummaryReader
from aris.modules.lyra.usage_history import UsageHistoryQuery, calendar_boundaries
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.published_shared_day import PublishedSharedDay
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import ReportVersionRead, select_report

if TYPE_CHECKING:
    from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader


class SelectedSavedDay(AccessContract):
    node_id: str = Field(min_length=1, max_length=128)
    day: date
    timezone: str | None
    source: Literal["calendar_day", "saved_weekly_report", "not_saved"]
    original: ReportVersionReference | None
    version: ReportVersionRead | None
    summary: SavedDailySummary | None


@dataclass(frozen=True)
class _DaySource:
    day: date
    zone: str | None
    source: Literal["calendar_day", "saved_weekly_report", "not_saved"]
    original: ReportVersionReference | None
    version: ReportVersionRead | None
    shared: PublishedSharedDay | None
    snapshot_id: UUID | None
    expected: tuple[str, str] | None


def selected_personal_day(
    reader: "CoverageScheduleReader", db: Session, actor: ActorContext, node_id: str, day: date
) -> SelectedSavedDay:
    """Caller owns the transaction; both selection paths retain current own-read checks."""
    return _selected_day(reader, db, actor, node_id, day, mode="mine")


def selected_node_day(
    reader: "CoverageScheduleReader", db: Session, actor: ActorContext, node_id: str, day: date
) -> SelectedSavedDay:
    return _selected_day(reader, db, actor, node_id, day, mode="node")


def _selected_day(
    reader: "CoverageScheduleReader",
    db: Session,
    actor: ActorContext,
    node_id: str,
    day: date,
    *,
    mode: Literal["mine", "node"],
) -> SelectedSavedDay:
    return selected_saved_days(reader, db, actor, node_id, (day,), mode=mode)[0]


def selected_saved_days(
    reader: "CoverageScheduleReader",
    db: Session,
    actor: ActorContext,
    node_id: str,
    days: tuple[date, ...],
    *,
    mode: Literal["mine", "node"],
    include_owner_usage: bool = True,
) -> tuple[SelectedSavedDay, ...]:
    """One bounded calendar selection and seven-summary batches, without interval bodies."""
    if (
        not 1 <= len(days) <= 31
        or days != tuple(sorted(set(days)))
        or (days[-1] - days[0]).days >= 31
        or days[0] < date.min + timedelta(days=8)
        or days[-1] > date.max - timedelta(days=8)
    ):
        raise DomainError("VALIDATION_ERROR", "Select at most 31 ordered calendar days", 422)
    reader.require_report_in_transaction(db, actor, node_id, mode)
    first = days[0] - timedelta(days=days[0].weekday())
    last = days[-1] - timedelta(days=days[-1].weekday())
    start = datetime.combine(first, time.min, UTC)
    page = reader.list_reports_in_transaction(
        db,
        actor,
        UsageHistoryQuery(
            node_id=node_id,
            start_at=start - timedelta(days=1),
            end_at=datetime.combine(last, time.min, UTC) + timedelta(days=8),
            timezone="UTC",
        ),
        mode=mode,
        limit=8,
    )
    if page.next_cursor is not None or len({item.week for item in page.items}) != len(page.items):
        raise DomainError("CONFLICT", "Saved daily calendar is ambiguous", 409)
    reports = {}
    for item in page.items:
        if not first <= item.week <= last:
            continue
        result = reader._published_report(db, actor, item.id, node_id=node_id, mode=mode)
        selected = select_report(db, result, now=reader.clock())
        reports[item.week] = (result, selected)
    repo = CoverageScheduleRepository(db)
    active = tuple(
        status
        for id in reader.plan_ids
        if (status := repo.get(id)) is not None
        and status.definition.daily_rollups
        and status.definition.calendar.scope.id == node_id
    )
    if len(active) > 1:
        raise DomainError("CONFLICT", "Multiple daily report calendars for this node", 409)
    sources = []
    for day in days:
        week = day - timedelta(days=day.weekday())
        original = version = shared = expected = snapshot_id = zone = None
        source: Literal["calendar_day", "saved_weekly_report", "not_saved"] = "not_saved"
        if week in reports:
            result, selected = reports[week]
            entry = next((item for item in selected.report.days if item.day == day), None)
            if entry is None:
                raise DomainError("CONFLICT", "Saved weekly report lacks its selected day", 409)
            original = ReportVersionReference(id=result.id, fingerprint=result.fingerprint)
            version = selected.version
            shared = selected.shared_days.get(day)
            zone = selected.report.query.timezone
            snapshot_id = entry.snapshot_id
            expected = (entry.snapshot_fingerprint, entry.rollup_fingerprint)
            source = "saved_weekly_report"
        elif active:
            status = active[0]
            zone = status.definition.calendar.timezone
            if week == status.next_week:
                target = next(
                    (
                        item
                        for item in daily_coverage_targets(status.definition, week)
                        if item.day == day
                    ),
                    None,
                )
                if target is not None and target.query.end_at <= reader.clock():
                    snapshot_id = target.snapshot_id
                    source = "calendar_day"
        sources.append(
            _DaySource(day, zone, source, original, version, shared, snapshot_id, expected)
        )
    windows = UsageWindowReader(reader.sessions, personal_node_projection=True, clock=reader.clock)
    windows.access = reader.access
    ids = tuple(item.snapshot_id for item in sources if item.snapshot_id is not None)
    summaries = {}
    for offset in range(0, len(ids), 7):
        summaries.update(
            SavedDailySummaryReader(windows).read_many_in_transaction(
                db,
                actor,
                ids[offset : offset + 7],
                node_id=node_id,
                mode=mode,
                include_owner_usage=include_owner_usage and mode == "node",
            )
        )
    values = []
    for source_day in sources:
        day, zone, expected = source_day.day, source_day.zone, source_day.expected
        summary = summaries.get(source_day.snapshot_id) if source_day.snapshot_id else None
        if summary is not None:
            bounds = calendar_boundaries(day, day, summary.query.timezone)
            if (
                summary.query.node_id != node_id
                or summary.query.owner_id != (actor.actor_id if mode == "mine" else None)
                or summary.scope != mode
                or summary.query.timezone != zone
                or (summary.query.start_at, summary.query.end_at) != (bounds[0], bounds[-1])
                or (
                    expected is not None
                    and expected
                    != (summary.snapshot_fingerprint, summary.source_summary_fingerprint)
                )
            ):
                raise DomainError("CONFLICT", "Saved day differs from its calendar source", 409)
            if source_day.shared:
                summary = source_day.shared.corrected_summary(summary)
        values.append(
            SelectedSavedDay(
                node_id=node_id,
                day=day,
                timezone=zone,
                source=source_day.source,
                original=source_day.original,
                version=source_day.version,
                summary=summary,
            )
        )
    reader.require_report_in_transaction(db, actor, node_id, mode)
    return tuple(values)
