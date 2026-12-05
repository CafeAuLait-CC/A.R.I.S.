"""Bounded closed-week progress and candidate metadata for aggregate succession."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.lyra.daily_aggregate_models import (
    DailyAggregateRetirementRow,
    DailyAggregateWorkRow,
)
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class DailyAggregateWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, DailyAggregateWorkRow
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    w.state == "completed",
                    w.stage == "done",
                    select(DayDetailRetirementRow.id)
                    .where(DayDetailRetirementRow.work_id == w.id)
                    .exists(),
                    ~select(p.work_id).where(p.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def get(self, id: UUID) -> DailyAggregateWorkRow | None:
        return self.db.scalar(
            select(DailyAggregateWorkRow)
            .where(DailyAggregateWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(self, plans: tuple[UUID, ...], now: datetime) -> DailyAggregateWorkRow | None:
        p, w = DailyAggregateWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(p)
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
                p.available_at <= now,
            )
            .order_by(p.available_at, p.work_id)
            .limit(1)
            .with_for_update(of=p, skip_locked=True)
        )

    def next_due_at(self, plans: tuple[UUID, ...]) -> datetime | None:
        p, w = DailyAggregateWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def days(self, id: UUID) -> tuple[UUID, ...]:
        return tuple(
            UUID(value)
            for value in self.db.scalars(
                select(DayDetailRetirementRow.snapshot_id)
                .where(DayDetailRetirementRow.work_id == str(id))
                .order_by(DayDetailRetirementRow.snapshot_id)
                .limit(33)
            )
        )

    def candidate(self, id: UUID) -> UUID | None:
        d, r = DayDetailRetirementRow, DailyAggregateRetirementRow
        value = self.db.scalar(
            select(d.snapshot_id)
            .where(
                d.work_id == str(id),
                ~select(r.snapshot_id).where(r.snapshot_id == d.snapshot_id).exists(),
            )
            .order_by(d.snapshot_id)
            .limit(1)
        )
        return UUID(value) if value else None

    def failed_count(self, plans: tuple[UUID, ...]) -> int:
        p, w = DailyAggregateWorkRow, WeekRetentionWorkRow
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(p)
                .join(w, w.id == p.work_id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    p.state == "failed",
                )
            )
            or 0
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = DailyAggregateWorkRow, WeekRetentionWorkRow
        rows = self.db.execute(
            select(p, w.week)
            .join(w, w.id == p.work_id)
            .where(w.plan_id.in_(tuple(str(id) for id in plans)))
            .order_by(w.week.desc(), w.id)
            .limit(8)
        )
        return tuple(
            dict(
                work_id=row.work_id,
                week=week.isoformat(),
                state=row.state,
                retired_count=row.retired_count,
                net_removed_bytes=row.net_removed_bytes,
                failures=row.failures,
                reason=row.reason,
                updated_at=utc(row.updated_at).isoformat(),
                next_due_at=utc(row.available_at).isoformat() if row.available_at else None,
            )
            for row, week in rows
        )
