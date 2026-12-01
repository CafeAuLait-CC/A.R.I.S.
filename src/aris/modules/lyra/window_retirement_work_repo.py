"""Bound maintenance discovery and original evidence selection, without loading bodies."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select
from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementWorkRow
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow
from aris.modules.lyra.window_retirement_models import (
    WindowDetailRetirementRow,
    WindowDetailRetirementWorkRow,
)


class WindowDetailRetirementWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, WindowDetailRetirementWorkRow
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    w.state == "completed",
                    select(SegmentSetRetirementWorkRow.work_id)
                    .where(
                        SegmentSetRetirementWorkRow.work_id == w.id,
                        SegmentSetRetirementWorkRow.state == "completed",
                    )
                    .exists(),
                    ~select(p.work_id).where(p.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def get(self, id: UUID) -> WindowDetailRetirementWorkRow | None:
        return self.db.scalar(
            select(WindowDetailRetirementWorkRow)
            .where(WindowDetailRetirementWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(self, plans: tuple[UUID, ...], now: datetime) -> WindowDetailRetirementWorkRow | None:
        p, w = WindowDetailRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = WindowDetailRetirementWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = WindowDetailRetirementWorkRow, WeekRetentionWorkRow
        rows = self.db.execute(
            select(p, w.week, w.canonical_request)
            .join(w, w.id == p.work_id)
            .where(w.plan_id.in_(tuple(str(id) for id in plans)))
            .order_by(w.week.desc(), w.id)
            .limit(8)
        )
        return tuple(
            dict(
                work_id=row.work_id,
                week=week.isoformat(),
                node_id=json.loads(request)["source"]["node_id"],
                state=row.state,
                retired_count=row.retired_count,
                skipped_count=row.skipped_count,
                removed_bytes=row.removed_bytes,
                failures=row.failures,
                reason=row.reason,
                updated_at=utc(row.updated_at).isoformat(),
                next_due_at=utc(row.available_at).isoformat() if row.available_at else None,
            )
            for row, week, request in rows
        )

    def failed_count(self, plans: tuple[UUID, ...]) -> int:
        p, w = WindowDetailRetirementWorkRow, WeekRetentionWorkRow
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

    def candidates(
        self,
        *,
        node_id: str,
        start_at: datetime,
        end_at: datetime,
        captured_before: datetime,
        after_id: str | None,
    ) -> tuple[tuple[UUID, int], ...]:
        a, c, d = UsageWindowSnapshotRow, WindowDetailRetirementRow, DayDetailRetirementRow
        size = (
            func.octet_length(a.canonical_snapshot)
            if self.db.get_bind().dialect.name == "postgresql"
            else func.length(cast(a.canonical_snapshot, LargeBinary))
        )
        query = select(a.id, size).where(
            a.node_id == node_id,
            a.owner_id.is_(None),
            a.start_at >= start_at,
            a.end_at <= end_at,
            a.created_at <= captured_before,
            ~select(c.snapshot_id).where(c.snapshot_id == a.id).exists(),
            ~select(d.snapshot_id).where(d.snapshot_id == a.id).exists(),
        )
        if after_id is not None:
            query = query.where(a.id > after_id)
        return tuple(
            (UUID(id), int(length)) for id, length in self.db.execute(query.order_by(a.id).limit(8))
        )
