"""Bound maintenance discovery and original evidence selection, without loading bodies."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, LargeBinary, cast, func, literal_column, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement

from aris.core.time import utc
from aris.modules.lyra.acceptance_retirement_models import AcceptanceRetirementWorkRow
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.models import (
    StableWindowAcceptanceRow,
    StableWindowPlanRow,
    UsageRecordingJobRow,
    UsageRecordingPipelineBatchRow,
    UsageRecordingPlanRow,
    UsageTraceCursorRow,
    UsageTraceRecordRow,
)
from aris.modules.lyra.trace_retirement_models import (
    TraceRetirementRow,
    TraceRetirementWorkRow,
)
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class TraceRetirementWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, TraceRetirementWorkRow
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    w.state == "completed",
                    select(AcceptanceRetirementWorkRow.work_id)
                    .where(
                        AcceptanceRetirementWorkRow.work_id == w.id,
                        AcceptanceRetirementWorkRow.state == "completed",
                    )
                    .exists(),
                    ~select(p.work_id).where(p.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def get(self, id: UUID) -> TraceRetirementWorkRow | None:
        return self.db.scalar(
            select(TraceRetirementWorkRow)
            .where(TraceRetirementWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(self, plans: tuple[UUID, ...], now: datetime) -> TraceRetirementWorkRow | None:
        p, w = TraceRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = TraceRetirementWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = TraceRetirementWorkRow, WeekRetentionWorkRow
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

    def failed_count(self, plans: tuple[UUID, ...]) -> int:
        p, w = TraceRetirementWorkRow, WeekRetentionWorkRow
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
        self, consumer: str, through_seq: int, completed_at: datetime, after_revision: int | None
    ) -> tuple[tuple[UUID, int, int], ...]:
        r, t, c = TraceRetirementRow, UsageTraceRecordRow, UsageTraceCursorRow
        column = t.canonical_record
        size = (
            func.octet_length(column)
            if self.db.get_bind().dialect.name == "postgresql"
            else func.length(cast(column, LargeBinary))
        )
        query = (
            select(t.id, t.revision, size)
            .join(c, c.consumer_id == t.consumer_id)
            .join(UsageRecordingPipelineBatchRow, UsageRecordingPipelineBatchRow.id == t.id)
            .where(
                t.consumer_id == consumer,
                t.after_seq <= through_seq,
                t.created_at <= completed_at,
                t.revision < c.revision - 1,
                ~select(r.record_id).where(r.record_id == t.id).exists(),
            )
        )
        if after_revision is not None:
            query = query.where(t.revision > after_revision)
        return tuple(
            (UUID(id), int(revision), int(length))
            for id, revision, length in self.db.execute(query.order_by(t.revision).limit(16))
        )

    def _dependency_queries(self, ids: tuple[UUID, ...]) -> tuple[Select[Any], ...]:
        if not 1 <= len(ids) <= 16:
            raise ValueError("Trace dependency reads require a bounded batch")
        keys = tuple(str(id) for id in ids)

        def field(column: Any, *path: str) -> ColumnElement[Any]:
            return (
                func.json_extract_path_text(cast(column, JSON), *path)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.json_extract(column, "$." + ".".join(path))
            )

        p, s, j, a = (
            UsageRecordingPlanRow,
            StableWindowPlanRow,
            UsageRecordingJobRow,
            StableWindowAcceptanceRow,
        )
        return (
            select(p.id).where(p.next_partition < p.partition_count, p.source_record_id.in_(keys)),
            select(s.key).where(
                s.next_window < s.planned_windows,
                field(s.canonical_plan, "latest", "window", "reference", "record_id").in_(keys),
            ),
            select(j.id).where(
                j.state != "completed",
                or_(
                    field(j.canonical_request, "reference", "record_id").in_(keys),
                    field(j.canonical_request, "partition", "reference", "record_id").in_(keys),
                ),
            ),
            select(j.id)
            .join(a, a.key == field(j.canonical_request, "key"))
            .where(
                # This is a fixed terminal state, not a caller parameter. A
                # generic prepared plan otherwise estimates most jobs unfinished
                # and repeatedly scans acceptance JSON instead of using its PK.
                j.state != literal_column("'completed'"),
                field(a.canonical_record, "request", "window", "reference", "record_id").in_(keys),
            ),
        )

    def blocked_ids(self, ids: tuple[UUID, ...]) -> bool:
        return any(
            self.db.scalar(query.limit(1)) is not None for query in self._dependency_queries(ids)
        )

    def other_recording_pins(self, ids: tuple[UUID, ...]) -> bool:
        """Jobs and partition plans cannot be released by a stable-layout proof."""
        queries = self._dependency_queries(ids)
        return any(
            self.db.scalar(query.limit(1)) is not None for query in (queries[0], *queries[2:])
        )

    def pending_stable_keys(self, ids: tuple[UUID, ...]) -> tuple[str, ...]:
        # The extra key is a sentinel. Classify every candidate, including blocked
        # plans, before deciding that none can execute; never filter by error alone.
        query = self._dependency_queries(ids)[1]
        return tuple(self.db.scalars(query.order_by(StableWindowPlanRow.key).limit(513)))

    def awaiting_source_retirement(
        self,
        consumer: str,
        through_seq: int,
        start: datetime,
        end: datetime,
        after_revision: int | None,
    ) -> bool:
        t, c, r = UsageTraceRecordRow, UsageTraceCursorRow, TraceRetirementRow
        query = (
            select(t.id)
            .join(c, c.consumer_id == t.consumer_id)
            .join(UsageRecordingPipelineBatchRow, UsageRecordingPipelineBatchRow.id == t.id)
            .where(
                t.consumer_id == consumer,
                t.after_seq > through_seq,
                t.created_at >= start,
                t.created_at < end,
                t.revision < c.revision - 1,
                ~select(r.record_id).where(r.record_id == t.id).exists(),
            )
        )
        if after_revision is not None:
            query = query.where(t.revision > after_revision)
        return self.db.scalar(query.limit(1)) is not None
