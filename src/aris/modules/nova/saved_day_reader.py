"""Select one retained calendar day without rebuilding it or reading interval bodies."""

from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal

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
    reader.require_report_in_transaction(db, actor, node_id, mode)
    week = day - timedelta(days=day.weekday())
    start = datetime.combine(week, time.min, UTC)
    page = reader.list_reports_in_transaction(
        db,
        actor,
        UsageHistoryQuery(
            node_id=node_id,
            start_at=start - timedelta(days=1),
            end_at=start + timedelta(days=8),
            timezone="UTC",
        ),
        mode=mode,
        limit=3,
    )
    matches = tuple(item for item in page.items if item.week == week)
    if len(matches) > 1:
        raise DomainError("CONFLICT", "Saved daily calendar is ambiguous", 409)
    original = version = None
    shared = None
    expected = None
    snapshot_id = None
    zone = None
    source: Literal["calendar_day", "saved_weekly_report", "not_saved"] = "not_saved"
    if matches:
        result = reader._published_report(db, actor, matches[0].id, node_id=node_id, mode=mode)
        selected = select_report(db, result, now=reader.clock())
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
    else:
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
        if active:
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
    summary = None
    if snapshot_id is not None:
        windows = UsageWindowReader(
            reader.sessions, personal_node_projection=True, clock=reader.clock
        )
        windows.access = reader.access
        summary = (
            SavedDailySummaryReader(windows)
            .read_many_in_transaction(
                db,
                actor,
                (snapshot_id,),
                node_id=node_id,
                mode=mode,
                include_owner_usage=mode == "node",
            )
            .get(snapshot_id)
        )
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
            if shared:
                summary = shared.corrected_summary(summary)
    reader.require_report_in_transaction(db, actor, node_id, mode)
    return SelectedSavedDay(
        node_id=node_id,
        day=day,
        timezone=zone,
        source=source,
        original=original,
        version=version,
        summary=summary,
    )
