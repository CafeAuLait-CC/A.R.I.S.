"""Bound maintenance discovery and original evidence selection, without loading bodies."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, LargeBinary, cast, func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.util import AliasedClass
from sqlalchemy.sql import ColumnElement

from aris.core.time import utc
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.derivation_retirement_models import (
    DerivationRetirementRow,
    DerivationRetirementWorkRow,
)
from aris.modules.lyra.models import (
    StableRecordingLinkRow,
    StableWindowAcceptanceRow,
    UsageDerivation,
    UsageLedgerEntryRow,
    UsageLedgerOperationRow,
    UsageRecordingJobRow,
)
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


class DerivationRetirementWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def undiscovered(self, plans: tuple[UUID, ...]) -> tuple[UUID, ...]:
        w, p = WeekRetentionWorkRow, DerivationRetirementWorkRow
        return tuple(
            UUID(id)
            for id in self.db.scalars(
                select(w.id)
                .where(
                    w.plan_id.in_(tuple(str(id) for id in plans)),
                    w.state == "completed",
                    ~select(p.work_id).where(p.work_id == w.id).exists(),
                )
                .order_by(w.week, w.id)
                .limit(8)
            )
        )

    def get(self, id: UUID) -> DerivationRetirementWorkRow | None:
        return self.db.scalar(
            select(DerivationRetirementWorkRow)
            .where(DerivationRetirementWorkRow.work_id == str(id))
            .with_for_update()
        )

    def next(self, plans: tuple[UUID, ...], now: datetime) -> DerivationRetirementWorkRow | None:
        p, w = DerivationRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = DerivationRetirementWorkRow, WeekRetentionWorkRow
        return self.db.scalar(
            select(func.min(p.available_at))
            .join(w, w.id == p.work_id)
            .where(
                w.plan_id.in_(tuple(str(id) for id in plans)),
                p.state.in_(("ready", "waiting")),
            )
        )

    def recent(self, plans: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        p, w = DerivationRetirementWorkRow, WeekRetentionWorkRow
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
        p, w = DerivationRetirementWorkRow, WeekRetentionWorkRow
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

    def derivation_id(
        self, operation: type[UsageLedgerOperationRow] | AliasedClass[UsageLedgerOperationRow]
    ) -> ColumnElement[str]:
        if self.db.get_bind().dialect.name == "postgresql":
            return func.json_extract_path_text(
                cast(operation.canonical_request, JSON), "derivation_id"
            )
        return func.json_extract(operation.canonical_request, "$.derivation_id")

    def candidates(
        self,
        node: str,
        start: datetime,
        before: datetime,
        after_as_of: datetime | None = None,
        after_id: str | None = None,
        created_before: datetime | None = None,
    ) -> tuple[tuple[str, str, int], ...]:
        d, o, link, a, e, job = (
            UsageDerivation,
            UsageLedgerOperationRow,
            StableRecordingLinkRow,
            StableWindowAcceptanceRow,
            UsageLedgerEntryRow,
            UsageRecordingJobRow,
        )
        latest = (
            select(a.run_id, func.max(e.end_at).label("last_end"))
            .join(link, link.window_key == a.key)
            .join(e, e.id == link.entry_id)
            .where(a.node_id == node)
            .group_by(a.run_id)
            .subquery()
        )
        if self.db.get_bind().dialect.name == "postgresql":
            size = func.octet_length(d.canonical_request) + func.octet_length(d.canonical_result)
        else:
            size = func.length(cast(d.canonical_request, LargeBinary)) + func.length(
                cast(d.canonical_result, LargeBinary)
            )
        position: list[ColumnElement[bool]] = []
        if after_as_of is not None and after_id is not None:
            position.append(
                (d.as_of > after_as_of) | ((d.as_of == after_as_of) & (d.id > after_id))
            )
        if created_before is not None:
            position.append(d.created_at <= created_before)
        rows = self.db.execute(
            select(
                d.id,
                o.id,
                size,
            )
            .join(o, self.derivation_id(o) == d.id)
            .join(link, link.operation_id == o.id)
            .join(
                a,
                a.key == link.window_key,
            )
            .join(e, e.id == link.entry_id)
            .join(latest, latest.c.run_id == a.run_id)
            .join(job, job.id == o.id)
            .where(
                d.node_id == node,
                a.node_id == node,
                e.node_id == node,
                d.as_of >= start,
                d.as_of < before,
                e.start_at >= start,
                e.end_at < before,
                job.state == "completed",
                *position,
                e.end_at < latest.c.last_end,
                ~select(DerivationRetirementRow.derivation_id)
                .where(DerivationRetirementRow.derivation_id == d.id)
                .exists(),
            )
            .order_by(d.as_of, d.id)
            .limit(16)
        ).all()
        return tuple((row[0], row[1], int(row[2])) for row in rows)
