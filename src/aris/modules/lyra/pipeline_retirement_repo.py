"""Bounded source-week leaf queries; historical provenance stays with its original owner."""

from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, and_, case, cast, delete, func, or_, select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.models import UsageRecordingPipelineBatchRow, UsageTraceRecordRow
from aris.modules.lyra.pipeline_retirement_models import PipelineRetirementWorkRow
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow

BATCH_TEXT_FIELDS = (
    "id",
    "event_id",
    "consumer_id",
    "attestation_id",
    "segment_set_id",
    "canonical_batch",
    "fingerprint",
)


def expired_position_header() -> Any:
    r = TraceRetirementRow
    return or_(
        r.canonical_receipt.like('{"assessment_scope":"retired_trace_capsule_detail"%'),
        r.canonical_receipt.like('{"assessment_scope":"retired_empty_trace_position"%'),
    )


class PipelineRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def _size(self) -> Any:
        b = UsageRecordingPipelineBatchRow

        def size(name: str) -> Any:
            value = getattr(b, name)
            return (
                func.octet_length(value)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.length(cast(value, LargeBinary))
            )

        return sum(size(name) for name in BATCH_TEXT_FIELDS)

    def totals(self, work_id: UUID) -> tuple[int, int]:
        b, r = UsageRecordingPipelineBatchRow, TraceRetirementRow
        count, length = self.db.execute(
            select(func.count(), func.coalesce(func.sum(self._size()), 0))
            .select_from(b)
            .join(r, r.record_id == b.id)
            .where(r.work_id == str(work_id))
        ).one()
        return int(count), int(length)

    def discovery_ids(self, plans: tuple[str, ...]) -> tuple[UUID, ...]:
        p, c, w, r, b = (
            WeekRetentionWorkRow,
            TraceCapsuleWorkRow,
            PipelineRetirementWorkRow,
            TraceRetirementRow,
            UsageRecordingPipelineBatchRow,
        )
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(c.work_id)
                .join(p, p.id == c.work_id)
                .where(
                    p.plan_id.in_(plans),
                    select(r.record_id)
                    .join(b, b.id == r.record_id)
                    .where(
                        r.work_id == c.work_id,
                        expired_position_header(),
                    )
                    .exists(),
                    ~select(w.work_id).where(w.work_id == c.work_id).exists(),
                )
                .order_by(p.week, c.work_id)
                .limit(8)
            )
        )

    def work(self, id: UUID, *, lock: bool = False) -> PipelineRetirementWorkRow | None:
        query = select(PipelineRetirementWorkRow).where(
            PipelineRetirementWorkRow.work_id == str(id)
        )
        if lock:
            query = query.with_for_update()
        return self.db.scalar(query.execution_options(populate_existing=True))

    def due_id(self, plans: tuple[str, ...], now: datetime) -> UUID | None:
        w, p = PipelineRetirementWorkRow, WeekRetentionWorkRow
        value = self.db.scalar(
            select(w.work_id)
            .join(p, p.id == w.work_id)
            .where(p.plan_id.in_(plans), w.state.in_(("ready", "waiting")), w.available_at <= now)
            .order_by(p.week, w.work_id)
            .limit(1)
        )
        return UUID(value) if value else None

    def candidates(self, work_id: UUID, after: int) -> tuple[tuple[UUID, int], ...]:
        b, r, s = UsageRecordingPipelineBatchRow, TraceRetirementRow, UsageTraceRecordRow
        rows = self.db.execute(
            select(b.id, s.revision, self._size())
            .join(r, r.record_id == b.id)
            .join(s, s.id == b.id)
            .where(
                r.work_id == str(work_id),
                s.revision > after,
                expired_position_header(),
            )
            .order_by(s.revision)
            .limit(16)
        ).all()
        if sum(row[2] for row in rows) > 8 * 1024 * 1024:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Pipeline batch read budget exceeded", 503)
        return tuple((UUID(id), int(revision)) for id, revision, _ in rows)

    def first_remaining_revision(self, work_id: UUID) -> int | None:
        b, r, s = UsageRecordingPipelineBatchRow, TraceRetirementRow, UsageTraceRecordRow
        return self.db.scalar(
            select(func.min(s.revision))
            .select_from(b)
            .join(r, r.record_id == b.id)
            .join(s, s.id == b.id)
            .where(r.work_id == str(work_id))
        )

    def delete(self, ids: tuple[UUID, ...]) -> None:
        if not 1 <= len(ids) <= 16 or len(set(ids)) != len(ids):
            raise ValueError("Pipeline row exits require at most sixteen unique IDs")
        removed = (
            self.db.execute(
                delete(UsageRecordingPipelineBatchRow)
                .where(UsageRecordingPipelineBatchRow.id.in_(tuple(str(id) for id in ids)))
                .returning(UsageRecordingPipelineBatchRow.id)
            )
            .scalars()
            .all()
        )
        if set(removed) != {str(id) for id in ids}:
            raise DomainError("CONFLICT", "Pipeline batch membership changed", 409)

    def next_due_at(self, plans: tuple[str, ...]) -> datetime | None:
        w, p = PipelineRetirementWorkRow, WeekRetentionWorkRow
        value = self.db.scalar(
            select(func.min(w.available_at))
            .join(p, p.id == w.work_id)
            .where(p.plan_id.in_(plans), w.state.in_(("ready", "waiting")))
        )
        return utc(value) if value is not None else None

    def failed_count(self, plans: tuple[str, ...]) -> int:
        w, p = PipelineRetirementWorkRow, WeekRetentionWorkRow
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(w)
                .join(p, p.id == w.work_id)
                .where(p.plan_id.in_(plans), w.state == "failed")
            )
            or 0
        )

    def recent(self, plans: tuple[str, ...]) -> tuple[dict[str, Any], ...]:
        w, p = PipelineRetirementWorkRow, WeekRetentionWorkRow
        rows = self.db.scalars(
            select(w)
            .join(p, p.id == w.work_id)
            .where(p.plan_id.in_(plans))
            .order_by(w.updated_at.desc(), w.work_id)
            .limit(8)
        )
        return tuple(
            {
                **{
                    key: getattr(row, key)
                    for key in (
                        "work_id",
                        "state",
                        "failures",
                        "after_revision",
                        "original_count",
                        "retired_count",
                        "removed_bytes",
                        "reason",
                    )
                },
                "next_due_at": utc(row.available_at).isoformat() if row.available_at else None,
                "updated_at": utc(row.updated_at).isoformat(),
            }
            for row in rows
        )

    def log_work_page(
        self, plans: tuple[str, ...], after: tuple[date, UUID] | None = None
    ) -> tuple[tuple[date, UUID], ...]:
        """Keyset metadata hints only; never a row-disposal authorization."""
        w, p = PipelineRetirementWorkRow, WeekRetentionWorkRow
        query = select(p.week, w.work_id).join(p, p.id == w.work_id).where(p.plan_id.in_(plans))
        if after is not None:
            query = query.where(
                or_(p.week > after[0], and_(p.week == after[0], w.work_id > str(after[1])))
            )
        return tuple(
            (week, UUID(id))
            for week, id in self.db.execute(query.order_by(p.week, w.work_id).limit(2))
        )

    def log_discovery_epoch(self, plans: tuple[str, ...], now: datetime) -> tuple[Any, ...]:
        """A cache invalidation hint; complete source authority is checked separately."""
        w, p = PipelineRetirementWorkRow, WeekRetentionWorkRow
        stable = or_(
            w.state == "completed",
            and_(
                w.state == "waiting",
                w.reason == "WAITING_TRACE_CAPSULE_DETAIL",
                w.available_at > now,
            ),
        )
        count, retired, removed, updated, stable_count = self.db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(w.retired_count), 0),
                func.coalesce(func.sum(w.removed_bytes), 0),
                func.max(w.updated_at),
                func.coalesce(func.sum(case((stable, 1), else_=0)), 0),
            )
            .select_from(w)
            .join(p, p.id == w.work_id)
            .where(p.plan_id.in_(plans))
        ).one()
        return (
            int(count),
            int(retired),
            int(removed),
            utc(updated).isoformat() if updated else None,
            int(stable_count),
        )

    def log_source_ids(self, work_id: UUID) -> tuple[UUID, ...]:
        r, s = TraceRetirementRow, UsageTraceRecordRow
        ids = tuple(
            self.db.scalars(
                select(r.record_id)
                .join(s, s.id == r.record_id)
                .where(
                    r.work_id == str(work_id),
                    expired_position_header(),
                )
                .order_by(s.revision)
                .limit(65537)
            )
        )
        if len(ids) > 65536:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Pipeline log source inventory is bounded", 503
            )
        return tuple(UUID(id) for id in ids)

    def log_source_page(self, work_id: UUID, after: UUID | None) -> tuple[UUID, ...]:
        r, s = TraceRetirementRow, UsageTraceRecordRow
        query = (
            select(r.record_id)
            .join(s, s.id == r.record_id)
            .where(r.work_id == str(work_id), expired_position_header())
        )
        if after is not None:
            query = query.where(r.record_id > str(after))
        return tuple(UUID(id) for id in self.db.scalars(query.order_by(r.record_id).limit(129)))

    def log_present(self, ids: tuple[UUID, ...]) -> frozenset[UUID]:
        if not 1 <= len(ids) <= 32:
            raise ValueError("Pipeline log closure requires at most32 sources")
        return frozenset(
            UUID(id)
            for id in self.db.scalars(
                select(UsageRecordingPipelineBatchRow.id).where(
                    UsageRecordingPipelineBatchRow.id.in_(tuple(str(id) for id in ids))
                )
            )
        )
