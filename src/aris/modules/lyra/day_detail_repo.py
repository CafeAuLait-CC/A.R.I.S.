"""Exact provenance and retirement reads; never rebuild missing detail."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.daily_rollup_models import DailyUsageRollupRow
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow, DaySnapshotProvenanceRow
from aris.modules.lyra.day_detail_schemas import (
    DayDetailRetirementReceipt,
    detail_tombstone,
)
from aris.modules.lyra.day_provenance import DaySnapshotProvenance
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


def inconsistent_day_retirement() -> DomainError:
    return DomainError(
        "DEPENDENCY_UNAVAILABLE", "Stored day detail provenance is inconsistent", 503
    )


class DayDetailRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def provenance(self, id: UUID) -> DaySnapshotProvenance | None:
        p, w, d = DaySnapshotProvenanceRow, UsageWindowSnapshotRow, DailyUsageRollupRow
        row = self.db.execute(
            select(
                p,
                w.event_id,
                w.node_id,
                w.owner_id,
                w.start_at,
                w.end_at,
                w.created_at,
                w.fingerprint,
                d.snapshot_fingerprint,
                d.fingerprint,
            )
            .join(w, w.id == p.snapshot_id)
            .join(d, d.snapshot_id == p.snapshot_id)
            .where(p.snapshot_id == str(id))
        ).one_or_none()
        if row is None:
            return None
        return self._provenance(*row._tuple())

    @staticmethod
    def _provenance(
        saved: DaySnapshotProvenanceRow,
        event_id: str,
        node_id: str,
        owner_id: str | None,
        start_at: datetime,
        end_at: datetime,
        created_at: datetime,
        fp: str,
        snapshot_fp: str,
        rollup_fp: str,
    ) -> DaySnapshotProvenance:
        try:
            if len(saved.canonical_provenance.encode()) > 65536:
                raise ValueError("oversized provenance")
            value = DaySnapshotProvenance.model_validate_json(saved.canonical_provenance)
            if (
                canonical_trace(value) != saved.canonical_provenance
                or str(value.snapshot_id) != saved.snapshot_id
                or value.snapshot_fingerprint != saved.snapshot_fingerprint
                or value.fingerprint != saved.fingerprint
                or (
                    str(value.event_id),
                    value.query.node_id,
                    None,
                    value.query.start_at,
                    value.query.end_at,
                    value.created_at,
                    value.snapshot_fingerprint,
                    value.snapshot_fingerprint,
                    saved.rollup_fingerprint,
                )
                != (
                    event_id,
                    node_id,
                    owner_id,
                    utc(start_at),
                    utc(end_at),
                    utc(created_at),
                    fp,
                    snapshot_fp,
                    rollup_fp,
                )
                or saved.node_id != value.query.node_id
                or utc(saved.saved_at) < value.created_at
            ):
                raise ValueError("provenance binding differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_day_retirement() from None

    def completed(self, snapshot_id: UUID) -> DayDetailRetirementReceipt | None:
        evidence = self.completed_with_provenance(snapshot_id)
        return evidence[0] if evidence is not None else None

    def completed_with_provenance(
        self, snapshot_id: UUID
    ) -> tuple[DayDetailRetirementReceipt, DaySnapshotProvenance] | None:
        return self.completed_batch((snapshot_id,)).get(snapshot_id)

    def completed_batch(
        self, ids: tuple[UUID, ...]
    ) -> dict[UUID, tuple[DayDetailRetirementReceipt, DaySnapshotProvenance]]:
        if not ids:
            return {}
        if len(ids) > 8 or len(set(ids)) != len(ids):
            raise ValueError("Select at most eight distinct day retirement receipts")
        r, w = DayDetailRetirementRow, UsageWindowSnapshotRow
        p, d = DaySnapshotProvenanceRow, DailyUsageRollupRow
        rows = self.db.execute(
            select(
                r,
                func.substr(w.canonical_snapshot, 1, 1025),  # schema bounds a tombstone to 1024
                p,
                w.event_id,
                w.node_id,
                w.owner_id,
                w.start_at,
                w.end_at,
                w.created_at,
                w.fingerprint,
                d.snapshot_fingerprint,
                d.fingerprint,
            )
            .join(w, w.id == r.snapshot_id)
            .outerjoin(p, p.snapshot_id == r.snapshot_id)
            .outerjoin(d, d.snapshot_id == r.snapshot_id)
            .where(r.snapshot_id.in_(tuple(map(str, ids))))
        )
        result = {}
        for row in rows:
            (
                saved,
                tombstone,
                header,
                event_id,
                node,
                owner,
                start,
                end,
                created,
                fp,
                snapshot_fp,
                rollup_fp,
            ) = row
            if header is None or snapshot_fp is None or rollup_fp is None:
                raise inconsistent_day_retirement()
            provenance = self._provenance(
                header, event_id, node, owner, start, end, created, fp, snapshot_fp, rollup_fp
            )
            receipt = self._receipt(saved, tombstone, fp, node, provenance)
            result[receipt.request.snapshot_id] = receipt, provenance
        return result

    @staticmethod
    def _receipt(
        saved: DayDetailRetirementRow,
        tombstone: str,
        fp: str,
        node: str,
        provenance: DaySnapshotProvenance,
    ) -> DayDetailRetirementReceipt:
        try:
            if len(saved.canonical_receipt.encode()) > 8192:
                raise ValueError("oversized day retirement receipt")
            value = DayDetailRetirementReceipt.model_validate_json(saved.canonical_receipt)
            request = value.request
            if (
                canonical_trace(value) != saved.canonical_receipt
                or canonical_trace(request) != saved.canonical_request
                or detail_tombstone(request) != saved.canonical_tombstone
                or (
                    str(request.id),
                    str(request.snapshot_id),
                    str(request.work_id),
                    request.node_id,
                    request.expected_snapshot_fingerprint,
                    request.expected_rollup_fingerprint,
                    request.expected_provenance_fingerprint,
                    request.fingerprint,
                    value.fingerprint,
                    value.retired_at,
                    str(value.authorizing_lease),
                )
                != (
                    saved.id,
                    saved.snapshot_id,
                    saved.work_id,
                    saved.node_id,
                    saved.snapshot_fingerprint,
                    saved.rollup_fingerprint,
                    saved.provenance_fingerprint,
                    saved.request_fingerprint,
                    saved.fingerprint,
                    utc(saved.retired_at),
                    saved.lease_token,
                )
                or tombstone != saved.canonical_tombstone
                or fp != request.expected_snapshot_fingerprint
                or node != request.node_id
            ):
                raise ValueError("retirement receipt binding differs")
            if (
                provenance.fingerprint != request.expected_provenance_fingerprint
                or provenance.original_canonical_bytes != value.original_canonical_bytes
            ):
                raise ValueError("retired provenance is unavailable")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_day_retirement() from None

    def append_provenance(
        self, value: DaySnapshotProvenance, rollup_fingerprint: str, *, saved_at: datetime
    ) -> None:
        self.db.add(
            DaySnapshotProvenanceRow(
                snapshot_id=str(value.snapshot_id),
                node_id=value.query.node_id,
                snapshot_fingerprint=value.snapshot_fingerprint,
                rollup_fingerprint=rollup_fingerprint,
                fingerprint=value.fingerprint,
                canonical_provenance=canonical_trace(value),
                saved_at=saved_at,
            )
        )
        self.db.flush()

    def retire(self, value: DayDetailRetirementReceipt) -> None:
        request = value.request
        self.db.add(
            DayDetailRetirementRow(
                id=str(request.id),
                snapshot_id=str(request.snapshot_id),
                work_id=str(request.work_id),
                lease_token=str(value.authorizing_lease),
                node_id=request.node_id,
                snapshot_fingerprint=request.expected_snapshot_fingerprint,
                rollup_fingerprint=request.expected_rollup_fingerprint,
                provenance_fingerprint=request.expected_provenance_fingerprint,
                request_fingerprint=request.fingerprint,
                fingerprint=value.fingerprint,
                canonical_request=canonical_trace(request),
                canonical_receipt=canonical_trace(value),
                canonical_tombstone=detail_tombstone(request),
                retired_at=value.retired_at,
            )
        )
        # INSERT atomically replaces only the matching original body via the database guard.
        self.db.flush()
        if self.completed(request.snapshot_id) != value:
            raise inconsistent_day_retirement()
