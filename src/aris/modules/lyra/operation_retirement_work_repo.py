"""Bound maintenance discovery and original evidence selection, without loading bodies."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select
from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.derivation_retirement_models import (
    DerivationRetirementRow,
    DerivationRetirementWorkRow,
)
from aris.modules.lyra.models import (
    UsageDerivation,
    UsageLedgerOperationRow,
    UsageRecordingJobRow,
)
from aris.modules.lyra.operation_retirement_models import (
    LedgerOperationRetirementRow,
    LedgerOperationRetirementWorkRow,
)
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class LedgerOperationRetirementWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, LedgerOperationRetirementWorkRow
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    w.state == "completed",
                    select(DerivationRetirementWorkRow.work_id)
                    .where(
                        DerivationRetirementWorkRow.work_id == w.id,
                        DerivationRetirementWorkRow.state == "completed",
                    )
                    .exists(),
                    ~select(p.work_id).where(p.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def get(self, id: UUID) -> LedgerOperationRetirementWorkRow | None:
        return self.db.scalar(
            select(LedgerOperationRetirementWorkRow)
            .where(LedgerOperationRetirementWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(
        self, plans: tuple[UUID, ...], now: datetime
    ) -> LedgerOperationRetirementWorkRow | None:
        p, w = LedgerOperationRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = LedgerOperationRetirementWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = LedgerOperationRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = LedgerOperationRetirementWorkRow, WeekRetentionWorkRow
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
        work_id: UUID,
        after_as_of: datetime | None,
        after_id: str | None,
    ) -> tuple[tuple[UUID, UUID, int, datetime], ...]:
        r, operation, d = DerivationRetirementRow, UsageLedgerOperationRow, UsageDerivation

        def size(column: Any) -> Any:
            return (
                func.octet_length(column)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )

        query = (
            select(
                r.operation_id,
                r.derivation_id,
                size(operation.canonical_request)
                + size(operation.canonical_result)
                + size(r.canonical_receipt),
                d.as_of,
            )
            .select_from(r)
            .join(d, d.id == r.derivation_id)
            .join(operation, operation.id == r.operation_id)
            .join(UsageRecordingJobRow, UsageRecordingJobRow.id == r.operation_id)
            .where(
                r.work_id == str(work_id),
                UsageRecordingJobRow.state == "completed",
                ~select(LedgerOperationRetirementRow.operation_id)
                .where(LedgerOperationRetirementRow.operation_id == operation.id)
                .exists(),
            )
        )
        if after_as_of is not None and after_id is not None:
            query = query.where(
                (d.as_of > after_as_of) | ((d.as_of == after_as_of) & (r.operation_id > after_id))
            )
        return tuple(
            (UUID(id), UUID(derivation_id), int(length), utc(stamp))
            for id, derivation_id, length, stamp in self.db.execute(
                query.order_by(d.as_of, r.operation_id).limit(16)
            )
        )
