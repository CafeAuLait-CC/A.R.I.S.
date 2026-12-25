"""Anonymous physical GPU time, one year of completed local calendar days."""

from datetime import date, timedelta
from time import monotonic
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract, AccessRequest, AccessScope
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.general_usage import GeneralUsageService
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.nova.coverage_report_directory import _calendar_directory
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.published_shared_day import PublishedSharedDay

DAYS = 365


class ActivityDay(AccessContract):
    day: date
    recorded_microseconds: int | None = Field(ge=0)
    partial: bool


class GpuActivity(AccessContract):
    timezone: str
    node_count: int = Field(ge=1, le=8)
    days: tuple[ActivityDay, ...] = Field(min_length=DAYS, max_length=DAYS)


def _visible(
    reader: CoverageScheduleReader, db: Session, actor: ActorContext, nodes: tuple[str, ...]
) -> tuple[str, ...]:
    allowed = []
    for node in nodes:
        try:
            reader.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=actor.actor_id,
                    permission="usage.read_general",
                    scope=AccessScope(type="node", id=node),
                ),
            )
        except DomainError as exc:
            if exc.code != "PERMISSION_DENIED":
                raise
        else:
            allowed.append(node)
    if not allowed:
        raise DomainError("PERMISSION_DENIED", "No accessible GPU activity", 403)
    return tuple(allowed)


def _combine(day: date, totals: list[dict[date, tuple[int, bool]]]) -> ActivityDay:
    # An absent node is not a zero. Never paint a subset as the combined result.
    if any(day not in node for node in totals):
        return ActivityDay(day=day, recorded_microseconds=None, partial=False)
    amount = sum(node[day][0] for node in totals)
    partial = any(node[day][1] for node in totals)
    return ActivityDay(
        day=day, recorded_microseconds=None if partial and not amount else amount, partial=partial
    )


def gpu_activity(
    reader: CoverageScheduleReader,
    usage: GeneralUsageService,
    actor: ActorContext,
    nodes: tuple[str, ...],
) -> GpuActivity:
    if (
        not 1 <= len(nodes) <= 8
        or len(set(nodes)) != len(nodes)
        or reader.sessions.kw.get("bind") is not usage.sessions.kw.get("bind")
    ):
        raise ValueError("Activity requires distinct configured nodes in one database")
    now = reader.clock()
    deadline = monotonic() + 9
    totals: list[dict[date, tuple[int, bool]]] = []
    zone: str | None = None
    try:
        with reader.sessions() as db, db.no_autoflush:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            transaction_budget(db, 100, 1500, 8000)
            visible = _visible(reader, db, actor, nodes)
            for node in visible:
                query = UsageHistoryQuery(
                    node_id=node, start_at=now - timedelta(days=DAYS + 1), end_at=now
                )
                refs: dict[date, tuple[UUID, str | None, str | None]] = {}
                shared: dict[date, PublishedSharedDay] = {}
                cursor = None
                # Two directory pages cover even a year spanning 54 report weeks.
                for _ in range(2):
                    directory = _calendar_directory(
                        reader, db, actor, query, mode="node", before=cursor, limit=32
                    )
                    active = directory.active
                    if not active:
                        raise DomainError("NOT_FOUND", "No active daily calendar", 404)
                    current = active.definition.calendar.timezone
                    if zone is not None and zone != current:
                        raise DomainError("CONFLICT", "Activity calendars differ", 409)
                    zone = current
                    today = now.astimezone(ZoneInfo(zone)).date()
                    first = today - timedelta(days=DAYS)
                    for _, selected in directory.selected:
                        for entry in selected.report.days:
                            if first <= entry.day < today:
                                if entry.day in refs:
                                    raise DomainError("CONFLICT", "Duplicate activity day", 409)
                                refs[entry.day] = (
                                    entry.snapshot_id,
                                    entry.snapshot_fingerprint,
                                    entry.rollup_fingerprint,
                                )
                        shared.update(selected.shared_days)
                    cursor = directory.page.next_cursor
                    if not cursor:
                        break
                if cursor:
                    raise DomainError("CONFLICT", "Too many activity weeks", 409)
                assert active is not None and zone is not None
                for target in daily_coverage_targets(active.definition, active.next_week):
                    if first <= target.day < today and target.day not in refs:
                        refs[target.day] = (target.snapshot_id, None, None)
                values = usage.saved_activity_in_transaction(db, actor, node, zone, refs)
                for day, correction in shared.items():
                    if day in values:
                        source = correction.source
                        if refs[day] != (
                            source.snapshot_id,
                            source.snapshot_fingerprint,
                            source.rollup_fingerprint,
                        ):
                            raise DomainError("CONFLICT", "Activity correction source differs", 409)
                        values[day] = (
                            values[day][0] + correction.verified_delta(None),
                            correction.coverage != "complete",
                        )
                totals.append(values)
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Activity read budget exceeded", 503
                    )
        # Recheck outside the snapshot so a revoked grant cannot leave a cached projection.
        with reader.sessions() as db:
            transaction_budget(db, 100, 1000, 1000)
            if visible != _visible(reader, db, actor, nodes):
                raise DomainError("PERMISSION_DENIED", "Activity scope changed", 403)
        assert zone is not None
        return GpuActivity(
            timezone=zone,
            node_count=len(visible),
            days=tuple(_combine(first + timedelta(days=i), totals) for i in range(DAYS)),
        )
    except (DBAPIError, ValueError, TypeError, RecursionError):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "GPU activity is unavailable", 503) from None
