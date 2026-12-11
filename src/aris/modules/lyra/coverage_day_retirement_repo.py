"""Original day identities and explicit expired-range reads, not per-ID tombstones."""

import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.coverage_day_retirement_models import CoverageDayRetirementRow
from aris.modules.lyra.coverage_day_retirement_schemas import CoverageDaySeal
from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
from aris.modules.lyra.coverage_stream_models import CoverageStreamRow, CoverageStreamStepRow
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow, DaySnapshotProvenanceRow
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow


def expired_coverage_day() -> DomainError:
    return DomainError(
        "USAGE_DETAIL_EXPIRED",
        "Coverage journal expired; use its saved daily or weekly summary",
        410,
    )


def coverage_day_source_key(fingerprint: str) -> int:
    return int.from_bytes(
        hashlib.sha256(b"aris.lyra.coverage.day.source\0" + fingerprint.encode()).digest()[:8],
        signed=True,
    )


def lock_coverage_day_source(db: Session, fingerprint: str, *, shared: bool) -> None:
    if db.get_bind().dialect.name == "postgresql":
        key = coverage_day_source_key(fingerprint)
        function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        db.execute(text(f"SELECT {function}(:key)"), {"key": key})


class CoverageDayRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _scope(plans: tuple[UUID, ...]) -> ColumnElement[bool]:
        return CoverageDayRetirementRow.work_id.in_(
            select(WeekRetentionWorkRow.id).where(
                WeekRetentionWorkRow.plan_id.in_(tuple(str(p) for p in plans))
            )
        )

    def due_id(self, plans: tuple[UUID, ...], now: datetime) -> str | None:
        r = CoverageDayRetirementRow
        return self.db.scalar(
            select(r.stream_id)
            .where(r.state.in_(("ready", "blocked")), r.available_at <= now, self._scope(plans))
            .order_by(r.available_at, r.stream_id)
            .limit(1)
        )

    def next_due_at(self, plans: tuple[UUID, ...]) -> datetime | None:
        r = CoverageDayRetirementRow
        return self.db.scalar(
            select(func.min(r.available_at)).where(
                r.state.in_(("ready", "blocked")), self._scope(plans)
            )
        )

    def failed_count(self, plans: tuple[UUID, ...]) -> int:
        r = CoverageDayRetirementRow
        return int(
            self.db.scalar(
                select(func.count()).select_from(r).where(r.state == "failed", self._scope(plans))
            )
            or 0
        )

    def row(self, id: UUID, *, lock: bool = False) -> CoverageDayRetirementRow | None:
        return self.db.get(
            CoverageDayRetirementRow,
            str(id),
            populate_existing=True,
            with_for_update=True if lock else None,
        )

    def seal(self, id: UUID) -> CoverageDaySeal | None:
        row = self.row(id)
        if row is None:
            return None
        try:
            value = CoverageDaySeal.model_validate_json(row.canonical_seal)
            if canonical_trace(value) != row.canonical_seal or (
                str(value.state.plan.request.id),
                str(value.snapshot_id),
                str(value.work_id),
                str(value.source_prefix.id),
                value.fingerprint,
                value.sealed_at,
            ) != (
                row.stream_id,
                row.snapshot_id,
                row.work_id,
                row.prefix_id,
                row.fingerprint,
                utc(row.created_at),
            ):
                raise ValueError("Sealed day metadata differs")
            return value
        except (ValueError, TypeError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Sealed coverage day is inconsistent", 503
            ) from None

    def refuse_capture(
        self, fingerprint: str, node_id: str, start: datetime, end: datetime
    ) -> None:
        r, s = CoverageDayRetirementRow, CoverageStreamRow
        ids = tuple(
            self.db.scalars(
                select(r.stream_id)
                .join(s, s.id == r.stream_id)
                .where(
                    s.node_id == node_id,
                    s.start_at < end,
                    s.end_at > start,
                )
                .limit(65)
            )
        )
        if len(ids) > 64:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Coverage expiry selection is bounded", 503)
        for id in ids:
            seal = self.seal(UUID(id))
            if seal is not None and seal.state.plan.configuration.fingerprint == fingerprint:
                raise expired_coverage_day()
        # A report's exact refreshes leave in the earlier day-detail transaction.
        # Its genuine retained receipt must forbid recapture before the separate
        # stream-leaf maintenance has a chance to seal the same day.
        w, p, d = UsageWindowSnapshotRow, DaySnapshotProvenanceRow, DayDetailRetirementRow
        snapshots = tuple(
            self.db.scalars(
                select(w.id)
                .join(p, p.snapshot_id == w.id)
                .join(d, d.snapshot_id == p.snapshot_id)
                .where(w.node_id == node_id, w.start_at < end, w.end_at > start)
                .limit(65)
            )
        )
        if len(snapshots) > 64:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Retired day selection is bounded", 503)
        for id in snapshots:
            saved = DayDetailRepository(self.db).completed_with_provenance(UUID(id))
            if saved is not None and saved[1].configuration.fingerprint == fingerprint:
                raise expired_coverage_day()

    def page_ids(self, id: UUID, after: int) -> tuple[UUID, ...]:
        return tuple(
            UUID(v)
            for v in self.db.scalars(
                select(CoverageStreamStepRow.id)
                .where(
                    CoverageStreamStepRow.stream_id == str(id),
                    CoverageStreamStepRow.revision > after,
                )
                .order_by(CoverageStreamStepRow.revision)
                .limit(32)
            )
        )

    def shared_fragments(self, stream: UUID, ids: tuple[UUID, ...]) -> bool:
        return (
            bool(ids)
            and self.db.scalar(
                select(CoverageStreamStepRow.id)
                .where(
                    CoverageStreamStepRow.fragment_id.in_(tuple(str(v) for v in ids)),
                    CoverageStreamStepRow.stream_id != str(stream),
                )
                .limit(1)
            )
            is not None
        )

    def delete_page(self, ids: tuple[UUID, ...], fragments: tuple[UUID, ...]) -> None:
        result = tuple(
            self.db.scalars(
                delete(CoverageStreamStepRow)
                .where(CoverageStreamStepRow.id.in_(tuple(str(v) for v in ids)))
                .returning(CoverageStreamStepRow.id)
            )
        )
        if len(result) != len(ids):
            raise DomainError("CONFLICT", "Original step batch changed", 409)
        if fragments:
            result = tuple(
                self.db.scalars(
                    delete(CoverageFragmentRow)
                    .where(CoverageFragmentRow.id.in_(tuple(str(v) for v in fragments)))
                    .returning(CoverageFragmentRow.id)
                )
            )
            if len(result) != len(fragments):
                raise DomainError("CONFLICT", "Original fragment batch changed", 409)

    def remaining(self, id: UUID) -> int:
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(CoverageStreamStepRow)
                .where(CoverageStreamStepRow.stream_id == str(id))
            )
            or 0
        )
