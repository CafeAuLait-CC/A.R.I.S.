"""Bounded cursor, original capsule reads and guarded in-place technical successors."""

from collections.abc import Iterable
from datetime import datetime
from typing import Any, ClassVar
from typing import cast as typed_cast
from uuid import UUID

from sqlalchemy import LargeBinary, case, cast, func, literal_column, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_models import ClosedLedgerWorkRow
from aris.modules.lyra.empty_position_models import EmptyTracePositionWorkRow
from aris.modules.lyra.models import UsageTraceCursorRow, UsageTraceRecordRow
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementWorkRow
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_capsule_schemas import TraceCapsuleHeader
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow, TraceRetirementWorkRow
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow

CapsuleWork = TraceCapsuleWorkRow | EmptyTracePositionWorkRow


class TraceCapsuleRepository:
    work_model: ClassVar[type[CapsuleWork]] = TraceCapsuleWorkRow

    def __init__(self, db: Session) -> None:
        self.db = db

    def discovery_ids(self, plans: tuple[str, ...]) -> tuple[UUID, ...]:
        w, t = WeekRetentionWorkRow, TraceRetirementWorkRow
        work = self.work_model
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .join(t, t.work_id == w.id)
                .join(SegmentSetRetirementWorkRow, SegmentSetRetirementWorkRow.work_id == w.id)
                .join(ClosedLedgerWorkRow, ClosedLedgerWorkRow.work_id == w.id)
                .where(
                    w.plan_id.in_(plans),
                    w.state == "completed",
                    w.stage == "done",
                    t.state == "completed",
                    SegmentSetRetirementWorkRow.state == "completed",
                    ClosedLedgerWorkRow.state == "completed",
                    ~select(work.work_id).where(work.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def work(self, id: UUID, *, lock: bool = False) -> CapsuleWork | None:
        q = select(self.work_model).where(self.work_model.work_id == str(id))
        if lock:
            q = q.with_for_update()
        return typed_cast(
            CapsuleWork | None, self.db.scalar(q.execution_options(populate_existing=True))
        )

    def due_id(self, plans: tuple[str, ...], now: datetime) -> UUID | None:
        w, p = self.work_model, WeekRetentionWorkRow
        id = self.db.scalar(
            select(w.work_id)
            .join(p, p.id == w.work_id)
            .where(
                p.plan_id.in_(plans),
                w.state.in_(("ready", "waiting")),
                w.available_at <= now,
            )
            .order_by(p.week, w.work_id)
            .limit(1)
        )
        return UUID(id) if id else None

    def next_due_at(self, plans: tuple[str, ...]) -> datetime | None:
        w, p = self.work_model, WeekRetentionWorkRow
        value = self.db.scalar(
            select(func.min(w.available_at))
            .join(p, p.id == w.work_id)
            .where(p.plan_id.in_(plans), w.state.in_(("ready", "waiting")))
        )
        return utc(value) if value is not None else None

    def failed_count(self, plans: tuple[str, ...]) -> int:
        w, p = self.work_model, WeekRetentionWorkRow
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
        w, p = self.work_model, WeekRetentionWorkRow
        rows = typed_cast(
            Iterable[CapsuleWork],
            self.db.scalars(
                select(w)
                .join(p, p.id == w.work_id)
                .where(p.plan_id.in_(plans))
                .order_by(w.updated_at.desc(), w.work_id)
                .limit(8)
            ),
        )
        return tuple(
            {
                "work_id": r.work_id,
                "state": r.state,
                "retired_count": r.retired_count,
                "removed_bytes": r.removed_bytes,
                "after_revision": r.after_revision,
                "reason": r.reason,
                "next_due_at": utc(r.available_at).isoformat() if r.available_at else None,
            }
            for r in rows
        )

    def candidates(self, id: UUID, after_revision: int) -> tuple[tuple[UUID, int, int], ...]:
        c, r = TraceRetirementRow, UsageTraceRecordRow
        size = (
            func.octet_length(c.canonical_receipt)
            if self.db.get_bind().dialect.name == "postgresql"
            else func.length(cast(c.canonical_receipt, LargeBinary))
        )
        rows = self.db.execute(
            select(c.record_id, r.revision, size)
            .join(r, r.id == c.record_id)
            .where(
                c.work_id == str(id),
                r.revision > after_revision,
                c.canonical_receipt.like('{"assessment_scope":"retired_trace_artifact"%'),
            )
            .order_by(r.revision)
            .limit(16)
        ).all()
        if sum(row[2] for row in rows) > 8 * 1024 * 1024:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Trace capsules exceed the batch read budget", 503
            )
        return tuple((UUID(id), int(revision), int(size)) for id, revision, size in rows)

    def head_revision(self, consumer: str) -> int | None:
        return self.db.scalar(
            select(UsageTraceCursorRow.revision).where(UsageTraceCursorRow.consumer_id == consumer)
        )

    def first_remaining_named_revision(self, id: UUID) -> int | None:
        c, r = TraceRetirementRow, UsageTraceRecordRow
        named = self.remaining_predicate()
        return self.db.scalar(
            select(func.min(r.revision))
            .join(c, c.record_id == r.id)
            .where(c.work_id == str(id), named)
        )

    def remaining_predicate(self) -> Any:
        c = TraceRetirementRow
        if self.db.get_bind().dialect.name == "postgresql":
            before = cast(c.canonical_receipt, JSONB).op("#>")(
                literal_column("'{provenance,before,residency,open_runs}'")
            )
            after = cast(c.canonical_receipt, JSONB).op("#>")(
                literal_column("'{provenance,receipt,position,residency,open_runs}'")
            )
            named = (
                func.coalesce(func.jsonb_array_length(before), 0)
                + func.coalesce(func.jsonb_array_length(after), 0)
            ) > 0
        else:
            named = (
                func.coalesce(
                    func.json_array_length(
                        c.canonical_receipt, "$.provenance.before.residency.open_runs"
                    ),
                    0,
                )
                + func.coalesce(
                    func.json_array_length(
                        c.canonical_receipt, "$.provenance.receipt.position.residency.open_runs"
                    ),
                    0,
                )
            ) > 0
        return named

    def replace(self, header: TraceCapsuleHeader, *, expected_original: str) -> None:
        id = header.source.source.record_id
        changed = self.db.execute(
            update(TraceRetirementRow)
            .where(
                TraceRetirementRow.record_id == str(id),
                TraceRetirementRow.fingerprint == header.source.retirement_fingerprint,
                TraceRetirementRow.canonical_receipt == expected_original,
            )
            .values(canonical_receipt=canonical_trace(header))
            .returning(TraceRetirementRow.record_id)
        ).scalar_one_or_none()
        if changed != str(id):
            raise DomainError("CONFLICT", "Original trace capsule changed", 409)


class EmptyTracePositionRepository(TraceCapsuleRepository):
    work_model = EmptyTracePositionWorkRow

    def remaining_predicate(self) -> Any:
        # Typed body reads still validate every candidate. The inventory query
        # positively distinguishes absent fields from explicit null/empty ones.
        from sqlalchemy import and_, literal_column, or_
        from sqlalchemy.dialects.postgresql import JSONB

        c = TraceRetirementRow
        checks = []
        for path in (
            ("provenance", "before", "residency"),
            ("provenance", "receipt", "position", "residency"),
        ):
            if self.db.get_bind().dialect.name == "postgresql":
                value = cast(c.canonical_receipt, JSONB).op("#>")(
                    literal_column("'{" + ",".join(path) + "}'")
                )
                runs = value.op("->")(literal_column("'open_runs'"))
                kind, run_kind = func.jsonb_typeof(value), func.jsonb_typeof(runs)
                length = func.jsonb_array_length(
                    case((run_kind == "array", runs), else_=literal_column("'[]'::jsonb"))
                )
            else:
                prefix = "$." + ".".join(path)
                kind = func.json_type(c.canonical_receipt, prefix)
                run_kind = func.json_type(c.canonical_receipt, prefix + ".open_runs")
                length = func.json_array_length(c.canonical_receipt, prefix + ".open_runs")
            checks.append(
                or_(kind == "null", and_(kind == "object", run_kind == "array", length == 0))
            )
        return and_(*checks)
