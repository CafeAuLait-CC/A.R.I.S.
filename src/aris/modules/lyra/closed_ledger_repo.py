"""Verify the retained header/receipt against its exact typed segment marker."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, literal, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, aliased

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_models import (
    ClosedLedgerBoundaryRow,
    ClosedLedgerDeletionRow,
    ClosedLedgerWorkRow,
)
from aris.modules.lyra.closed_ledger_schemas import (
    ClosedLedgerBoundary,
    ClosedLedgerSourceProof,
    ClosedLedgerWeekReceipt,
    closed_segment_marker,
    expired_ledger_detail,
)
from aris.modules.lyra.daily_aggregate_models import DailyAggregateWorkRow
from aris.modules.lyra.ledger_schemas import canonical_ledger
from aris.modules.lyra.ledger_segment_decode import snapshot_closed_boundary
from aris.modules.lyra.models import (
    LedgerSegmentRow,
    UsageLedgerEntryRow,
    UsageLedgerOperationRow,
    UsageRecordingJobRow,
)
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow

if TYPE_CHECKING:
    from aris.modules.lyra.daily_aggregate_schemas import VerifiedDailyAggregateWeek


class ClosedLedgerRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def receipt(work: ClosedLedgerWorkRow, week: date) -> ClosedLedgerWeekReceipt:
        return ClosedLedgerWeekReceipt(
            work_id=UUID(work.work_id),
            node_id=work.node_id,
            week=week,
            daily_proof_fingerprint=work.proof_fingerprint,
            source_proof_fingerprint=work.source_proof_fingerprint,
            covered_since=utc(work.covered_since),
            sealed_before=utc(work.sealed_before),
            through_revision=work.through_revision,
            recording_revision=work.recording_revision,
            retired_entries=work.retired_entries,
            retired_operations=work.retired_operations,
            retired_segments=work.retired_segments,
            prior_receipt_fingerprint=work.prior_receipt_fingerprint,
            completed_at=utc(work.updated_at),
        )

    def prior_coverage(self, proof: VerifiedDailyAggregateWeek) -> ClosedLedgerWorkRow | None:
        first = utc(datetime.combine(proof.week, time.min, ZoneInfo(proof.plan.timezone)))
        previous = self.db.scalar(
            select(ClosedLedgerWorkRow)
            .where(
                ClosedLedgerWorkRow.node_id == proof.plan.source.node_id,
                ClosedLedgerWorkRow.sealed_before == first,
                ClosedLedgerWorkRow.state == "completed",
            )
            .order_by(ClosedLedgerWorkRow.work_id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if previous is None:
            return None
        from aris.modules.lyra.daily_aggregate_schemas import VerifiedDailyAggregateWeek

        old = VerifiedDailyAggregateWeek.model_validate_json(previous.canonical_proof)
        source = ClosedLedgerSourceProof.model_validate_json(previous.canonical_source_proof)
        if (
            old.plan.source != proof.plan.source
            or old.plan.timezone != proof.plan.timezone
            or old.fingerprint != previous.proof_fingerprint
            or source.fingerprint != previous.source_proof_fingerprint
            or source.daily_proof_fingerprint != old.fingerprint
            or self.receipt(previous, old.week).fingerprint != previous.receipt_fingerprint
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Previous closed coverage is inconsistent", 503
            )
        return previous

    def boundary(self, node_id: str) -> ClosedLedgerBoundary | None:
        return snapshot_closed_boundary(self.db, node_id, lambda: self._boundary(node_id))

    def _boundary(self, node_id: str) -> ClosedLedgerBoundary | None:
        selected = self.db.execute(
            select(ClosedLedgerBoundaryRow, ClosedLedgerWorkRow, LedgerSegmentRow)
            .outerjoin(
                ClosedLedgerWorkRow, ClosedLedgerWorkRow.work_id == ClosedLedgerBoundaryRow.work_id
            )
            .outerjoin(LedgerSegmentRow, LedgerSegmentRow.id == ClosedLedgerBoundaryRow.segment_id)
            .where(ClosedLedgerBoundaryRow.node_id == node_id)
            .execution_options(populate_existing=True)
        ).one_or_none()
        return self._verified_boundary(*selected) if selected is not None else None

    def _verified_boundary(
        self,
        row: ClosedLedgerBoundaryRow,
        work: ClosedLedgerWorkRow | None,
        segment: LedgerSegmentRow | None,
    ) -> ClosedLedgerBoundary:
        try:
            # Import only when a closed range exists; the public verifier owns
            # the successor contract, not a second projection of its tables.
            from aris.modules.lyra.daily_aggregate_schemas import VerifiedDailyAggregateWeek

            if len(row.canonical_boundary.encode()) > 8192:
                raise ValueError("oversized closed header")
            value = ClosedLedgerBoundary.model_validate_json(row.canonical_boundary)
            if work is None or segment is None or len(work.canonical_proof.encode()) > 16384:
                raise ValueError("missing closed-range receipt")
            proof = VerifiedDailyAggregateWeek.model_validate_json(work.canonical_proof)
            source = ClosedLedgerSourceProof.model_validate_json(work.canonical_source_proof)
            if (
                canonical_ledger(value) != row.canonical_boundary
                or value.node_id != row.node_id
                or value.fingerprint != row.fingerprint
                or str(value.work_id) != row.work_id
                or value.segment.head.revision != row.revision
                or value.sealed_before != utc(row.sealed_before)
                or value.daily_proof_fingerprint != proof.fingerprint
                or value.work_fingerprint != proof.work_fingerprint
                or value.work_id != proof.work_id
                or value.week != proof.week
                or value.node_id != proof.plan.source.node_id
                or work.node_id != value.node_id
                or work.proof_fingerprint != proof.fingerprint
                or source.fingerprint != work.source_proof_fingerprint
                or source.fingerprint != value.source_proof_fingerprint
                or source.node_id != value.node_id
                or canonical_ledger(source) != work.canonical_source_proof
                or canonical_ledger(proof) != work.canonical_proof
                or utc(work.sealed_before) != value.sealed_before
                or work.through_revision < value.segment.head.revision
                or source.work_id != proof.work_id
                or source.daily_proof_fingerprint != proof.fingerprint
                or work.state not in {"running", "ready", "waiting", "completed", "failed"}
                or str(value.segment.id) != row.segment_id
                or value.segment.fingerprint != segment.fingerprint
                or value.segment.configuration_fingerprint != segment.configuration_fingerprint
                or value.segment.created_at != utc(segment.created_at)
                or value.event_id != UUID(segment.event_id)
                or value.node_id != segment.node_id
                or value.first_revision != segment.first_revision
                or value.segment.head.revision != segment.last_revision
                or value.minimum_start != utc(segment.minimum_start)
                or value.maximum_end != utc(segment.maximum_end)
                or segment.previous_id is not None
                or segment.tail_entry_id is not None
                or segment.canonical_segment != closed_segment_marker(value)
                or row.canonical_marker != closed_segment_marker(value)
            ):
                raise ValueError("closed boundary source or marker differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Closed ledger boundary is inconsistent", 503
            ) from None

    def for_segment(self, segment_id: UUID) -> ClosedLedgerBoundary | None:
        node = self.db.scalar(
            select(ClosedLedgerBoundaryRow.node_id).where(
                ClosedLedgerBoundaryRow.segment_id == str(segment_id)
            )
        )
        return self.boundary(node) if node is not None else None

    def retained_report_boundary(
        self, node_id: str, start_at: datetime
    ) -> ClosedLedgerBoundary | None:
        """Read the detail cutoff and, for an empty closed week, its work in one snapshot."""
        historical_work = aliased(ClosedLedgerWorkRow)
        boundary_work = aliased(ClosedLedgerWorkRow)
        latest = (
            select(historical_work.work_id)
            .where(
                historical_work.node_id == node_id,
                historical_work.state == "completed",
                historical_work.sealed_before > start_at,
            )
            .order_by(historical_work.sealed_before.desc())
            .limit(1)
            .scalar_subquery()
        )
        row, work, source_work, segment = self.db.execute(
            select(ClosedLedgerBoundaryRow, ClosedLedgerWorkRow, boundary_work, LedgerSegmentRow)
            .select_from(select(literal(1).label("one")).subquery())
            .outerjoin(ClosedLedgerBoundaryRow, ClosedLedgerBoundaryRow.node_id == node_id)
            .outerjoin(
                ClosedLedgerWorkRow,
                and_(
                    ClosedLedgerBoundaryRow.node_id.is_(None), ClosedLedgerWorkRow.work_id == latest
                ),
            )
            .outerjoin(boundary_work, boundary_work.work_id == ClosedLedgerBoundaryRow.work_id)
            .outerjoin(LedgerSegmentRow, LedgerSegmentRow.id == ClosedLedgerBoundaryRow.segment_id)
            .execution_options(populate_existing=True)
        ).one()
        if row is not None:
            boundary = self._verified_boundary(row, source_work, segment)
            boundary.require_retained(start_at)
            return boundary
        if work is not None:
            self._reject_retired_work(node_id, work)
        return None

    def require_retained(self, node_id: str, start_at: datetime) -> ClosedLedgerBoundary | None:
        value = self.boundary(node_id)
        if value is not None:
            value.require_retained(start_at)
            return value
        # A node with no ledger entries has no segment to retain as a chain
        # anchor. Its completed, source-verified week still closes old writes.
        work = self.db.scalar(
            select(ClosedLedgerWorkRow)
            .where(
                ClosedLedgerWorkRow.node_id == node_id,
                ClosedLedgerWorkRow.state == "completed",
            )
            .order_by(ClosedLedgerWorkRow.sealed_before.desc())
            .limit(1)
        )
        if work is not None and start_at < utc(work.sealed_before):
            self._reject_retired_work(node_id, work)
        return None

    def _reject_retired_work(self, node_id: str, work: ClosedLedgerWorkRow) -> None:
        try:
            from aris.modules.lyra.daily_aggregate_schemas import VerifiedDailyAggregateWeek

            proof = VerifiedDailyAggregateWeek.model_validate_json(work.canonical_proof)
            source = ClosedLedgerSourceProof.model_validate_json(work.canonical_source_proof)
            if (
                source.fingerprint != work.source_proof_fingerprint
                or source.node_id != node_id
                or source.work_id != proof.work_id
                or source.daily_proof_fingerprint != proof.fingerprint
                or proof.fingerprint != work.proof_fingerprint
                or proof.plan.source.node_id != node_id
                or self.receipt(work, proof.week).fingerprint != work.receipt_fingerprint
                or canonical_ledger(source) != work.canonical_source_proof
            ):
                raise ValueError("Closed week proof differs")
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Closed week proof differs", 503) from None
        raise expired_ledger_detail()

    def advance_boundary(
        self,
        work: ClosedLedgerWorkRow,
        proof: VerifiedDailyAggregateWeek,
        source: ClosedLedgerSourceProof,
        previous: ClosedLedgerBoundary | None,
        last: Any,
        *,
        closed_at: datetime,
    ) -> ClosedLedgerBoundary:
        from aris.modules.lyra.ledger_repo import inconsistent

        db = self.db
        reference = last.segment if isinstance(last, ClosedLedgerBoundary) else last.reference()
        row = db.get(LedgerSegmentRow, str(reference.id))
        if row is None:
            raise inconsistent()
        draft = ClosedLedgerBoundary.model_construct(
            node_id=work.node_id,
            work_id=proof.work_id,
            work_fingerprint=proof.work_fingerprint,
            week=proof.week,
            daily_proof_fingerprint=proof.fingerprint,
            source_proof_fingerprint=source.fingerprint,
            sealed_before=utc(work.sealed_before),
            segment=reference,
            event_id=UUID(row.event_id),
            first_revision=row.first_revision,
            minimum_start=utc(row.minimum_start),
            maximum_end=utc(row.maximum_end),
            previous_boundary_fingerprint=previous.fingerprint if previous else None,
            closed_at=closed_at,
            fingerprint="0" * 64,
        )
        value = ClosedLedgerBoundary.model_validate(
            {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
        )
        current = db.get(ClosedLedgerBoundaryRow, work.node_id)
        if current is None:
            current = ClosedLedgerBoundaryRow(node_id=work.node_id)
            db.add(current)
        current.work_id, current.segment_id = str(proof.work_id), str(reference.id)
        current.revision, current.sealed_before = reference.head.revision, value.sealed_before
        current.fingerprint, current.canonical_boundary = value.fingerprint, canonical_ledger(value)
        current.canonical_marker = closed_segment_marker(value)
        db.flush()
        db.execute(
            update(LedgerSegmentRow)
            .where(LedgerSegmentRow.id == str(reference.id))
            .values(
                previous_id=None,
                tail_entry_id=None,
                canonical_segment=closed_segment_marker(value),
            )
        )
        return value

    def discovery_ids(self, plans: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            self.db.scalars(
                select(WeekRetentionWorkRow.id)
                .where(
                    WeekRetentionWorkRow.plan_id.in_(plans),
                    WeekRetentionWorkRow.state == "completed",
                    select(DailyAggregateWorkRow.work_id)
                    .where(
                        DailyAggregateWorkRow.work_id == WeekRetentionWorkRow.id,
                        DailyAggregateWorkRow.state == "completed",
                    )
                    .exists(),
                    ~select(ClosedLedgerWorkRow.work_id)
                    .where(ClosedLedgerWorkRow.work_id == WeekRetentionWorkRow.id)
                    .exists(),
                )
                .order_by(WeekRetentionWorkRow.week, WeekRetentionWorkRow.id)
                .limit(8)
            )
        )

    def failed_count(self, nodes: tuple[str, ...]) -> int:
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(ClosedLedgerWorkRow)
                .where(
                    ClosedLedgerWorkRow.state == "failed", ClosedLedgerWorkRow.node_id.in_(nodes)
                )
            )
            or 0
        )

    def recent(self, nodes: tuple[str, ...]) -> tuple[ClosedLedgerWorkRow, ...]:
        return tuple(
            self.db.scalars(
                select(ClosedLedgerWorkRow)
                .where(ClosedLedgerWorkRow.node_id.in_(nodes))
                .order_by(ClosedLedgerWorkRow.updated_at.desc(), ClosedLedgerWorkRow.work_id)
                .limit(8)
            )
        )

    def next_due_at(self, nodes: tuple[str, ...]) -> datetime | None:
        value = self.db.scalar(
            select(func.min(ClosedLedgerWorkRow.available_at)).where(
                ClosedLedgerWorkRow.state.in_(("ready", "waiting")),
                ClosedLedgerWorkRow.node_id.in_(nodes),
            )
        )
        return utc(value) if value is not None else None

    def due_id(self, nodes: tuple[str, ...], now: datetime) -> str | None:
        return self.db.scalar(
            select(ClosedLedgerWorkRow.work_id)
            .where(
                ClosedLedgerWorkRow.state.in_(("ready", "waiting")),
                ClosedLedgerWorkRow.available_at <= now,
                ClosedLedgerWorkRow.node_id.in_(nodes),
            )
            .order_by(ClosedLedgerWorkRow.sealed_before, ClosedLedgerWorkRow.work_id)
            .limit(1)
        )

    def work(self, id: UUID, *, lock: bool = False) -> ClosedLedgerWorkRow | None:
        query = select(ClosedLedgerWorkRow).where(ClosedLedgerWorkRow.work_id == str(id))
        if lock:
            query = query.with_for_update()
        return self.db.scalar(query.execution_options(populate_existing=True))

    def unindexed_tail(self, node: str, before: int) -> tuple[Any, ...]:
        return tuple(
            self.db.execute(
                select(
                    UsageLedgerEntryRow.revision,
                    UsageLedgerEntryRow.fingerprint,
                    UsageLedgerEntryRow.end_at,
                )
                .where(
                    UsageLedgerEntryRow.node_id == node,
                    UsageLedgerEntryRow.revision > before,
                )
                .order_by(UsageLedgerEntryRow.revision)
                .limit(128)
            ).all()
        )

    def remaining(self, node: str, end: datetime, before: int) -> int:
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(UsageLedgerEntryRow)
                .where(
                    UsageLedgerEntryRow.node_id == node,
                    UsageLedgerEntryRow.end_at <= end,
                    UsageLedgerEntryRow.revision > before,
                )
            )
            or 0
        )

    def segment_row(self, id: UUID) -> dict[str, Any]:
        return dict(
            self.db.execute(
                select(LedgerSegmentRow.__table__).where(LedgerSegmentRow.id == str(id))
            )
            .mappings()
            .one()
        )

    def delete_members(self, name: str, members: tuple[dict[str, Any], ...]) -> None:
        from aris.modules.lyra.closed_ledger_delete_repo import DELETE_KEYS, table
        from aris.modules.lyra.ledger_repo import inconsistent

        if len({row[DELETE_KEYS[name]] for row in members}) != len(members):
            raise inconsistent()
        # Reversal targets must outlive their reversing rows. Segment previous
        # links similarly retain the caller's descending chain order. Other
        # same-table members have no inter-member FK and can exit as a set.
        groups = (
            tuple(
                tuple(row for row in members if row["kind"] == kind)
                for kind in ("reversal", "measurement")
            )
            if name == "usage_ledger_entries"
            else (members,)
        )
        if sum(map(len, groups)) != len(members):
            raise inconsistent()
        chunk = 1 if name == "usage_ledger_segments" else 128
        for group in groups:
            for offset in range(0, len(group), chunk):
                ids = tuple(row[DELETE_KEYS[name]] for row in group[offset : offset + chunk])
                result = self.db.execute(
                    delete(table(name)).where(table(name).c[DELETE_KEYS[name]].in_(ids))
                )
                if cast(CursorResult[Any], result).rowcount != len(ids):
                    raise inconsistent()

    def clear_authority(self, id: UUID) -> None:
        self.db.execute(
            delete(ClosedLedgerDeletionRow).where(ClosedLedgerDeletionRow.work_id == str(id))
        )

    def retained_progress_references(
        self, entry_ids: tuple[str, ...], operation_ids: tuple[str, ...]
    ) -> tuple[set[str], set[str], set[str]]:
        if not 1 <= len(entry_ids) <= 64 or len(operation_ids) != len(entry_ids):
            raise ValueError("Progress closure reads require at most64 reference pairs")
        return (
            set(
                self.db.scalars(
                    select(UsageLedgerEntryRow.id).where(UsageLedgerEntryRow.id.in_(entry_ids))
                )
            ),
            set(
                self.db.scalars(
                    select(UsageLedgerOperationRow.id).where(
                        UsageLedgerOperationRow.id.in_(operation_ids)
                    )
                )
            ),
            set(
                self.db.scalars(
                    select(UsageRecordingJobRow.id).where(
                        UsageRecordingJobRow.id.in_(operation_ids)
                    )
                )
            ),
        )
