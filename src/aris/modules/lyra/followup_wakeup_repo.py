"""Bounded scheduling hints; these queries never authorize artifact disposal."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, case, cast, func, select
from sqlalchemy.orm import Session

from aris.modules.lyra.closed_ledger_models import ClosedLedgerBoundaryRow, ClosedLedgerWorkRow
from aris.modules.lyra.empty_position_models import EmptyTracePositionWorkRow
from aris.modules.lyra.pipeline_retirement_models import PipelineRetirementWorkRow
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class FollowupWakeupRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _plans(plans: tuple[UUID, ...]) -> tuple[str, ...]:
        if not 1 <= len(plans) <= 8 or len(set(plans)) != len(plans):
            raise ValueError("Follow-up wakeups require one to eight distinct plans")
        return tuple(map(str, plans))

    def capsules_after_boundary(self, plans: tuple[UUID, ...], now: datetime) -> tuple[UUID, ...]:
        return self._capsules_after_boundary(plans, now, TraceCapsuleWorkRow)

    def empty_capsules_after_boundary(
        self, plans: tuple[UUID, ...], now: datetime
    ) -> tuple[UUID, ...]:
        return self._capsules_after_boundary(plans, now, EmptyTracePositionWorkRow)

    def _capsules_after_boundary(
        self,
        plans: tuple[UUID, ...],
        now: datetime,
        model: type[TraceCapsuleWorkRow] | type[EmptyTracePositionWorkRow],
    ) -> tuple[UUID, ...]:
        c, w, b, closed = (
            model,
            WeekRetentionWorkRow,
            ClosedLedgerBoundaryRow,
            ClosedLedgerWorkRow,
        )
        node = (
            cast(w.canonical_request, JSON)["source"]["node_id"].as_string()
            if self.db.get_bind().dialect.name == "postgresql"
            else func.json_extract(w.canonical_request, "$.source.node_id")
        )
        query = (
            select(c.work_id)
            .join(w, w.id == c.work_id)
            .join(b, b.node_id == node)
            .join(closed, closed.work_id == b.work_id)
            .where(
                w.plan_id.in_(self._plans(plans)),
                c.state == "waiting",
                c.reason == "RETAINED_SOURCE_DEPENDENCY",
                c.failures < 3,
                c.available_at > now,
                closed.state == "completed",
                closed.updated_at > c.updated_at,
                closed.updated_at <= now,
            )
            .order_by(w.week, c.work_id)
            .limit(3)
        )
        return tuple(UUID(id) for id in self.db.scalars(query))

    def pipelines_after_capsule(self, plans: tuple[UUID, ...], now: datetime) -> tuple[UUID, ...]:
        p, c, w, empty = (
            PipelineRetirementWorkRow,
            TraceCapsuleWorkRow,
            WeekRetentionWorkRow,
            EmptyTracePositionWorkRow,
        )
        count = c.retired_count + func.coalesce(empty.retired_count, 0)
        updated = case((empty.updated_at > c.updated_at, empty.updated_at), else_=c.updated_at)
        query = (
            select(p.work_id)
            .join(w, w.id == p.work_id)
            .join(c, c.work_id == p.work_id)
            .outerjoin(empty, empty.work_id == p.work_id)
            .where(
                w.plan_id.in_(self._plans(plans)),
                p.state == "waiting",
                p.reason == "WAITING_TRACE_CAPSULE_DETAIL",
                p.failures < 3,
                p.available_at > now,
                c.state.in_(("ready", "waiting", "completed")),
                count > p.retired_count,
                updated > p.updated_at,
                updated <= now,
            )
            .order_by(w.week, p.work_id)
            .limit(3)
        )
        return tuple(UUID(id) for id in self.db.scalars(query))
