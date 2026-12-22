"""Bound maintenance discovery and original evidence selection, without loading bodies."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.derivation_retirement_models import (
    DerivationRetirementRow,
    DerivationRetirementWorkRow,
)
from aris.modules.lyra.entry_retirement_models import (
    LedgerEntryRetirementRow,
    LedgerEntryRetirementWorkRow,
)
from aris.modules.lyra.models import (
    StableRecordingLinkRow,
    UsageDerivation,
    UsageLedgerEntryRow,
    UsageRecordingJobRow,
)
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class LedgerEntryRetirementWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, LedgerEntryRetirementWorkRow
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

    def get(self, id: UUID) -> LedgerEntryRetirementWorkRow | None:
        return self.db.scalar(
            select(LedgerEntryRetirementWorkRow)
            .where(LedgerEntryRetirementWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(self, plans: tuple[UUID, ...], now: datetime) -> LedgerEntryRetirementWorkRow | None:
        p, w = LedgerEntryRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = LedgerEntryRetirementWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = LedgerEntryRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = LedgerEntryRetirementWorkRow, WeekRetentionWorkRow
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
        r, entry, d = DerivationRetirementRow, UsageLedgerEntryRow, UsageDerivation
        original_fingerprint = (
            cast(r.canonical_receipt, JSONB)["entry_fingerprint"].astext
            if self.db.get_bind().dialect.name == "postgresql"
            else func.json_extract(r.canonical_receipt, "$.entry_fingerprint")
        )

        def size(column: Any) -> Any:
            return (
                func.octet_length(column)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )

        query = (
            select(
                entry.id,
                r.derivation_id,
                size(entry.canonical_entry) + size(r.canonical_receipt),
                d.as_of,
            )
            .select_from(r)
            .join(d, d.id == r.derivation_id)
            # Follow the same operation -> entry keys as the original receipt
            # guard. A node-wide fingerprint search rescans every measurement.
            .join(StableRecordingLinkRow, StableRecordingLinkRow.operation_id == r.operation_id)
            .join(
                entry,
                (entry.id == StableRecordingLinkRow.entry_id)
                & (entry.node_id == r.node_id)
                & (entry.fingerprint == original_fingerprint),
            )
            .join(UsageRecordingJobRow, UsageRecordingJobRow.id == r.operation_id)
            .where(
                r.work_id == str(work_id),
                entry.kind == "measurement",
                UsageRecordingJobRow.state == "completed",
                ~select(LedgerEntryRetirementRow.entry_id)
                .where(LedgerEntryRetirementRow.entry_id == entry.id)
                .exists(),
            )
        )
        if after_as_of is not None and after_id is not None:
            query = query.where(
                (d.as_of > after_as_of) | ((d.as_of == after_as_of) & (entry.id > after_id))
            )
        return tuple(
            (UUID(id), UUID(derivation_id), int(length), utc(stamp))
            for id, derivation_id, length, stamp in self.db.execute(
                query.order_by(d.as_of, entry.id).limit(16)
            )
        )
