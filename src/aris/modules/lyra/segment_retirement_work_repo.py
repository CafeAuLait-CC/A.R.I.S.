"""Bound maintenance discovery and original evidence selection, without loading bodies."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select
from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.lyra.models import (
    UsageResidencySegmentSetRow,
    UsageTraceAttestationRow,
)
from aris.modules.lyra.segment_retirement_models import (
    SegmentSetRetirementRow,
    SegmentSetRetirementWorkRow,
)
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow, TraceRetirementWorkRow
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class SegmentSetRetirementWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, SegmentSetRetirementWorkRow
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    w.state == "completed",
                    select(TraceRetirementWorkRow.work_id)
                    .where(
                        TraceRetirementWorkRow.work_id == w.id,
                        TraceRetirementWorkRow.state == "completed",
                    )
                    .exists(),
                    ~select(p.work_id).where(p.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def get(self, id: UUID) -> SegmentSetRetirementWorkRow | None:
        return self.db.scalar(
            select(SegmentSetRetirementWorkRow)
            .where(SegmentSetRetirementWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(self, plans: tuple[UUID, ...], now: datetime) -> SegmentSetRetirementWorkRow | None:
        p, w = SegmentSetRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = SegmentSetRetirementWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = SegmentSetRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = SegmentSetRetirementWorkRow, WeekRetentionWorkRow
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
        self, work_id: UUID, after_revision: int | None
    ) -> tuple[tuple[UUID, UUID, int, int], ...]:
        a, t, r, c = (
            UsageResidencySegmentSetRow,
            UsageTraceAttestationRow,
            TraceRetirementRow,
            SegmentSetRetirementRow,
        )
        column = a.canonical_record
        size = (
            func.octet_length(column)
            if self.db.get_bind().dialect.name == "postgresql"
            else func.length(cast(column, LargeBinary))
        )
        query = (
            select(a.id, t.record_id, t.revision, size)
            .join(t, t.id == a.attestation_id)
            .join(r, r.record_id == t.record_id)
            .where(r.work_id == str(work_id), ~select(c.set_id).where(c.set_id == a.id).exists())
        )
        if after_revision is not None:
            query = query.where(t.revision > after_revision)
        return tuple(
            (UUID(id), UUID(source), int(revision), int(length))
            for id, source, revision, length in self.db.execute(
                query.order_by(t.revision).limit(16)
            )
        )
