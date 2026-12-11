"""Immutable shared-day evidence rows and their unique original-cell index."""

from datetime import datetime
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.models import (
    SharedDaySealedCellRow,
    SharedDaySealRow,
    UsageWindowSnapshotRow,
)
from aris.modules.lyra.shared_day_evidence import SharedDayEvidence, SharedDayEvidenceRequest
from aris.modules.lyra.shared_day_revision import MAX_DAY_EVIDENCE
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository

MAX_SEAL_BYTES = 2 * 1024 * 1024
ACTION = "lyra.shared_day_evidence.sealed"


class SharedDaySealRequest(IntervalContract):
    source: SharedDayEvidenceRequest
    expected_evidence_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class SharedDaySeal(IntervalContract):
    evidence: SharedDayEvidence
    audit_id: UUID
    sealed_by: UUID
    sealed_at: AwareDatetime


def _changes(value: SharedDayEvidence) -> dict[str, str | int | bool]:
    return {
        "snapshot_id": str(value.request.snapshot_id),
        "first_seq": value.request.first_seq,
        "last_seq": value.request.last_seq,
        "method": value.method_fingerprint,
        "source": value.source_fingerprint,
        "evidence": value.fingerprint,
    }


class SharedDaySealRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def references_for_days(
        self, node_id: str, days: dict[UUID, str], *, fingerprints: tuple[str, ...] | None = None
    ) -> tuple[SharedDaySealRequest, ...]:
        if not 1 <= len(days) <= 7:
            raise ValueError("Select a bounded set of original report days")
        row = SharedDaySealRow
        query = select(row.snapshot_id, row.first_seq, row.last_seq, row.fingerprint).where(
            row.node_id == node_id, row.snapshot_id.in_(tuple(map(str, days)))
        )
        if fingerprints is not None:
            if not 1 <= len(fingerprints) <= len(days) * MAX_DAY_EVIDENCE:
                raise ValueError("Invalid sealed reporting source count")
            query = query.where(row.fingerprint.in_(fingerprints))
        rows = self.db.execute(
            query.order_by(row.snapshot_id, row.first_seq, row.last_seq).limit(
                len(days) * MAX_DAY_EVIDENCE + 1
            )
        )
        requests = []
        per_day: dict[UUID, int] = {}
        for snapshot, first, last, fingerprint in rows:
            id = UUID(snapshot)
            per_day[id] = per_day.get(id, 0) + 1
            if per_day[id] > MAX_DAY_EVIDENCE:
                raise DomainError("VALIDATION_ERROR", "Too many seals for one reporting day", 422)
            requests.append(
                SharedDaySealRequest(
                    source=SharedDayEvidenceRequest(
                        node_id=node_id,
                        snapshot_id=id,
                        expected_snapshot_fingerprint=days[id],
                        first_seq=first,
                        last_seq=last,
                    ),
                    expected_evidence_fingerprint=fingerprint,
                )
            )
        return tuple(requests)

    def lock_day(self, source: SharedDayEvidenceRequest) -> None:
        row = UsageWindowSnapshotRow
        if (
            self.db.scalar(
                select(row.id)
                .where(row.id == str(source.snapshot_id), row.node_id == source.node_id)
                .with_for_update()
            )
            is None
        ):
            raise DomainError("NOT_FOUND", "Shared evidence day was not found", 404)

    def require_live_detail(self, source: SharedDayEvidenceRequest) -> None:
        # The day is locked first. Retirement replaces its body inside the same
        # transaction as the detail receipt, so this check cannot race the replacement.
        row = UsageWindowSnapshotRow
        fingerprint = self.db.scalar(
            select(row.fingerprint).where(
                row.id == str(source.snapshot_id),
                row.node_id == source.node_id,
                UsageWindowRepository.available_detail(),
            )
        )
        if fingerprint != source.expected_snapshot_fingerprint:
            raise DomainError("CONFLICT", "Original shared day detail changed before sealing", 409)

    def existing(self, request: SharedDaySealRequest) -> SharedDaySeal | None:
        source = request.source
        row = SharedDaySealRow
        stored = self.db.scalar(
            select(row).where(
                row.node_id == source.node_id,
                row.snapshot_id == str(source.snapshot_id),
                row.first_seq == source.first_seq,
                row.last_seq == source.last_seq,
            )
        )
        if stored is None:
            return None
        if stored.fingerprint != request.expected_evidence_fingerprint:
            raise DomainError("CONFLICT", "This range was sealed with different evidence", 409)
        try:
            evidence = SharedDayEvidence.model_validate_json(stored.canonical_evidence)
            if (
                evidence.request.expected_snapshot_fingerprint
                != source.expected_snapshot_fingerprint
            ):
                raise DomainError(
                    "CONFLICT", "The seal belongs to a different original snapshot", 409
                )
            if evidence.fingerprint != stored.fingerprint or evidence.request != source:
                raise ValueError("binding")
            audit = self.db.get(AuditEntry, stored.audit_id)
            if audit is None or (
                audit.action,
                audit.actor,
                audit.target,
                utc(audit.recorded_at),
                audit.changes,
            ) != (
                ACTION,
                stored.sealed_by,
                source.node_id,
                utc(stored.sealed_at),
                _changes(evidence),
            ):
                raise ValueError("audit")
            cells = SharedDaySealedCellRow
            indexed = self.db.execute(
                select(cells.snapshot_id, cells.gpu_uuid, cells.start_at)
                .where(cells.seal_fingerprint == stored.fingerprint)
                .limit(len(evidence.original_cells) + 1)
            )
            if {(sid, gpu, utc(start)) for sid, gpu, start in indexed} != {
                (str(source.snapshot_id), c.gpu_uuid, c.start_at) for c in evidence.original_cells
            }:
                raise ValueError("original cells")
            return SharedDaySeal(
                evidence=evidence,
                audit_id=UUID(stored.audit_id),
                sealed_by=UUID(stored.sealed_by),
                sealed_at=utc(stored.sealed_at),
            )
        except (ValueError, TypeError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Sealed shared residency is inconsistent", 503
            ) from None

    def add(self, evidence: SharedDayEvidence, actor: ActorContext, now: datetime) -> SharedDaySeal:
        body = canonical_trace(evidence)
        if len(body.encode()) > MAX_SEAL_BYTES:
            raise DomainError(
                "VALIDATION_ERROR", "Shared-day evidence exceeds the seal size budget", 422
            )
        source = evidence.request
        audit_id = uuid4()
        self.db.add(
            AuditEntry(
                id=str(audit_id),
                actor=str(actor.actor_id),
                action=ACTION,
                target=source.node_id,
                request_id=actor.request_id,
                recorded_at=now,
                changes=_changes(evidence),
            )
        )
        self.db.flush()
        self.db.add(
            SharedDaySealRow(
                fingerprint=evidence.fingerprint,
                snapshot_id=str(source.snapshot_id),
                node_id=source.node_id,
                first_seq=source.first_seq,
                last_seq=source.last_seq,
                canonical_evidence=body,
                audit_id=str(audit_id),
                sealed_by=str(actor.actor_id),
                sealed_at=now,
            )
        )
        self.db.flush()
        self.db.add_all(
            SharedDaySealedCellRow(
                snapshot_id=str(source.snapshot_id),
                gpu_uuid=c.gpu_uuid,
                start_at=c.start_at,
                seal_fingerprint=evidence.fingerprint,
            )
            for c in evidence.original_cells
        )
        self.db.flush()
        return SharedDaySeal(
            evidence=evidence, audit_id=audit_id, sealed_by=actor.actor_id, sealed_at=now
        )
