"""A bounded directory of published weekly results, with own totals only for members."""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, field_validator
from sqlalchemy.orm import Session

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleStatus,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.policy_schemas import PolicyContract
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_selection import SelectedCoverageReport, checked_report_selection

if TYPE_CHECKING:
    from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader


class CoverageReportCursor(PolicyContract):
    week: date
    id: UUID

    @field_validator("week")
    @classmethod
    def monday(cls, value: date) -> date:
        if value.weekday() != 0:
            raise ValueError("Weekly directory cursor requires a Monday")
        return value


class CoverageReportSummary(PolicyContract):
    source: Literal["daily_rollups"] = "daily_rollups"
    id: UUID
    node_id: str
    week: date
    timezone: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    created_at: AwareDatetime
    recorded_microseconds: int = Field(ge=0)
    coverage: Literal["complete", "partial", "unknown"]


class CoverageReportPage(PolicyContract):
    source: Literal["daily_rollups"] = "daily_rollups"
    items: tuple[CoverageReportSummary, ...] = Field(max_length=32)
    next_cursor: CoverageReportCursor | None


@dataclass(frozen=True)
class SavedReportDirectory:
    """Transaction-local checked sources; never a cache across reads or subjects."""

    page: CoverageReportPage
    selected: tuple[tuple[DailyCoveragePeriodResult, SelectedCoverageReport], ...]
    active: CoverageScheduleStatus | None


def daily_report_directory(
    reader: "CoverageScheduleReader",
    db: Session,
    actor: ActorContext,
    query: UsageHistoryQuery,
    *,
    mode: Literal["mine", "node"],
    before: CoverageReportCursor | None = None,
    limit: int = 16,
) -> CoverageReportPage:
    return saved_report_directory(
        reader, db, actor, query, mode=mode, before=before, limit=limit
    ).page


def saved_report_directory(
    reader: "CoverageScheduleReader",
    db: Session,
    actor: ActorContext,
    query: UsageHistoryQuery,
    *,
    mode: Literal["mine", "node"],
    before: CoverageReportCursor | None = None,
    limit: int = 16,
) -> SavedReportDirectory:
    query = UsageHistoryQuery.model_validate(query.model_dump(mode="json"))
    if before is not None:
        before = CoverageReportCursor.model_validate(before.model_dump(mode="json"))
    if type(limit) is not int or not 1 <= limit <= 32:
        raise DomainError("VALIDATION_ERROR", "Invalid weekly report page size", 422)
    reader.require_report_in_transaction(db, actor, query.node_id, mode)
    statuses = _calendar_plans(reader, CoverageScheduleRepository(db), query.node_id)
    result = _calendar_directory(
        reader, db, actor, query, statuses, mode=mode, before=before, limit=limit
    )
    reader.require_report_in_transaction(db, actor, query.node_id, mode)
    return result


def _calendar_plans(
    reader: "CoverageScheduleReader", repo: CoverageScheduleRepository, node_id: str
) -> tuple[CoverageScheduleStatus, ...]:
    active = tuple(
        status
        for id in reader.plan_ids
        if (status := repo.get(id)) is not None
        and status.definition.daily_rollups
        and status.definition.calendar.scope.id == node_id
    )
    if len(active) > 1:
        raise DomainError("CONFLICT", "Multiple daily report schedules for this node", 409)
    if not active:
        return ()
    current = active[0]
    earlier = tuple(
        sorted(
            reader._historical_plans(repo, current), key=lambda s: s.definition.calendar.first_week
        )
    )
    statuses = (*earlier, current)
    if len({s.definition.calendar.first_week for s in statuses}) != len(statuses):
        raise DomainError("CONFLICT", "Historical weekly report calendars overlap", 409)
    return statuses


def _calendar_directory(
    reader: "CoverageScheduleReader",
    db: Session,
    actor: ActorContext,
    query: UsageHistoryQuery,
    statuses: tuple[CoverageScheduleStatus, ...],
    *,
    mode: Literal["mine", "node"],
    before: CoverageReportCursor | None,
    limit: int,
) -> SavedReportDirectory:
    """Private sources only. Callers authorize their own projection before and after reading."""
    repo = CoverageScheduleRepository(db)
    if not statuses:
        return SavedReportDirectory(CoverageReportPage(items=(), next_cursor=None), (), None)
    current = statuses[-1]
    ranges = []
    by_id: dict[UUID, CoverageScheduleStatus] = {}
    for index, status in enumerate(statuses):
        start = status.definition.calendar.first_week
        stop = (
            min(status.next_week, statuses[index + 1].definition.calendar.first_week)
            if index + 1 < len(statuses)
            else status.next_week
        )
        if start < stop:
            ranges.append((status.definition.id, start, stop))
            by_id[status.definition.id] = status
    if not ranges:
        return SavedReportDirectory(CoverageReportPage(items=(), next_cursor=None), (), current)
    zone = ZoneInfo(current.definition.calendar.timezone)
    first, last = (
        query.start_at.astimezone(zone).date(),
        (query.end_at - timedelta(microseconds=1)).astimezone(zone).date(),
    )
    first -= timedelta(days=first.weekday())
    last -= timedelta(days=last.weekday())
    values = repo.daily_directory(
        tuple(ranges), first, last, (before.week, before.id) if before else None, limit
    )
    now = reader.clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Weekly directory clock requires a timezone")
    items = []
    checked = []
    selections = (
        ReportPublicationRepository(db).current_many(tuple(value.id for value in values))
        if values
        else {}
    )
    for value in values:
        status = by_id[value.schedule_id]
        selected = checked_report_selection(value, selections.get(value.id), now=now)
        report = selected.report
        if (
            value.definition_fingerprint != status.definition.fingerprint
            or report.query.node_id != query.node_id
            or report.query.timezone != zone.key
            or value.created_at > now
            or value.id != uuid5(value.schedule_id, value.week.isoformat())
            or report.end_at <= query.start_at
            or report.start_at >= query.end_at
        ):
            raise DomainError("CONFLICT", "Saved weekly report differs from its directory", 409)
        checked.append((value, selected))
        items.append(
            CoverageReportSummary(
                id=value.id,
                node_id=query.node_id,
                week=value.week,
                timezone=report.query.timezone,
                start_at=report.start_at,
                end_at=report.end_at,
                created_at=selected.saved_at,
                coverage=selected.coverage,
                recorded_microseconds=sum(
                    row.microseconds
                    for row in selected.durations
                    if (
                        row.state == "recorded"
                        if mode == "node"
                        else actor.actor_id in row.credited_owner_ids
                    )
                ),
            )
        )
    page = tuple(items[:limit])
    return SavedReportDirectory(
        CoverageReportPage(
            items=page,
            next_cursor=CoverageReportCursor(week=page[-1].week, id=page[-1].id)
            if len(items) > limit
            else None,
        ),
        tuple(checked[:limit]),
        current,
    )
