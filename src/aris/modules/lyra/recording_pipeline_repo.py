"""Immutable batch bindings; raw source and plan repositories keep their ownership."""

import hashlib
import json
from typing import Any, Literal, overload
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerPrefixProof
from aris.modules.lyra.models import (
    UsageRecordingPipelineBatchRow,
    UsageResidencySegmentSetRow,
    UsageTraceAttestationRow,
    UsageTraceRecordRow,
)
from aris.modules.lyra.recording_pipeline_schemas import (
    MAX_PIPELINE_BATCH_BYTES,
    StoredRecordingPipelineBatch,
)
from aris.modules.lyra.stable_pipeline_schemas import StoredStableRecordingPipelineBatch
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository


class RecordingPipelineRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self, id: UUID) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.lyra.pipeline.batch\x00" + id.bytes).digest()[:8], signed=True
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    @overload
    def get(
        self, id: UUID, *, mode: Literal["closed"] = "closed"
    ) -> StoredRecordingPipelineBatch | None: ...

    @overload
    def get(
        self, id: UUID, *, mode: Literal["stable"]
    ) -> StoredStableRecordingPipelineBatch | None: ...

    def get(
        self, id: UUID, *, mode: Literal["closed", "stable"] = "closed"
    ) -> StoredRecordingPipelineBatch | StoredStableRecordingPipelineBatch | None:
        return self._get(id, mode=mode)

    @staticmethod
    def _expired() -> DomainError:
        return DomainError(
            "USAGE_EVIDENCE_EXPIRED",
            "Original preparation detail has expired; use the saved daily or weekly summary",
            410,
        )

    def retirement_bindings(
        self, ids: tuple[UUID, ...], *, closed: ClosedLedgerPrefixProof
    ) -> dict[UUID, StoredStableRecordingPipelineBatch]:
        """A bounded technical binding page under the exact verified closed ancestor."""
        if not 1 <= len(ids) <= 16 or len(set(ids)) != len(ids):
            raise ValueError("Pipeline retirement bindings require at most sixteen unique IDs")
        rows = self._rows(ids)
        headers = TraceRetirementRepository(self.session).detail_headers(ids)
        output = {}
        for id in ids:
            if id not in rows:
                raise DomainError("CONFLICT", "Original pipeline batch disappeared", 409)
            value = self._get(id, mode="stable", allow_expired=True, row=rows[id])
            header = headers.get(id)
            if (
                not isinstance(value, StoredStableRecordingPipelineBatch)
                or header is None
                or closed.receipt.work_id != header.source.work_id
                or closed.receipt.fingerprint != header.closed_receipt_fingerprint
                or closed.plan.source.agent_id != value.configuration.trace.agent_id
                or closed.plan.source.node_id != value.configuration.trace.node_id
                or header.source.source.configuration != value.configuration.trace
                or header.source.source.record_fingerprint != value.source_record_fingerprint
                or header.source.source.revision != value.revision
                or header.source.source.before_after_seq + 1 != value.first_seq
                or header.source.source.after_seq != value.last_seq
            ):
                raise DomainError("CONFLICT", "Pipeline retirement source differs", 409)
            output[id] = value
        return output

    def _rows(self, ids: tuple[UUID, ...]) -> dict[UUID, dict[str, Any]]:
        rows = (
            self.session.execute(
                select(
                    *UsageRecordingPipelineBatchRow.__table__.c,
                    TraceRetirementRow.record_id.label("source_retirement_id"),
                    UsageTraceRecordRow.fingerprint.label("source_fingerprint"),
                    UsageTraceRecordRow.source_count.label("source_count"),
                    UsageTraceRecordRow.after_seq.label("last_seq"),
                    UsageTraceRecordRow.created_at.label("source_created_at"),
                    UsageTraceAttestationRow.fingerprint.label("attestation_fingerprint"),
                    UsageTraceAttestationRow.record_id.label("attested_record_id"),
                    UsageResidencySegmentSetRow.attestation_id.label("segmented_attestation_id"),
                    UsageResidencySegmentSetRow.fingerprint.label("segment_set_fingerprint"),
                )
                .join(
                    UsageTraceRecordRow, UsageTraceRecordRow.id == UsageRecordingPipelineBatchRow.id
                )
                .outerjoin(
                    TraceRetirementRow,
                    TraceRetirementRow.record_id == UsageRecordingPipelineBatchRow.id,
                )
                .join(
                    UsageTraceAttestationRow,
                    UsageTraceAttestationRow.id == UsageRecordingPipelineBatchRow.attestation_id,
                )
                .join(
                    UsageResidencySegmentSetRow,
                    UsageResidencySegmentSetRow.id == UsageRecordingPipelineBatchRow.segment_set_id,
                )
                .where(UsageRecordingPipelineBatchRow.id.in_(tuple(str(id) for id in ids)))
            )
            .mappings()
            .all()
        )
        return {UUID(row["id"]): dict(row) for row in rows}

    def _get(
        self,
        id: UUID,
        *,
        mode: Literal["closed", "stable"],
        allow_expired: bool = False,
        row: dict[str, Any] | None = None,
    ) -> StoredRecordingPipelineBatch | StoredStableRecordingPipelineBatch | None:
        if row is None:
            row = self._rows((id,)).get(id)
        if row is None:
            # A broken FK must not look like an operation that never committed.
            if (
                self.session.scalar(
                    select(UsageRecordingPipelineBatchRow.id).where(
                        UsageRecordingPipelineBatchRow.id == str(id)
                    )
                )
                is not None
            ):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Pipeline batch dependency is missing", 503
                )
            if TraceRetirementRepository(self.session).detail_headers((id,)):
                raise self._expired()
            return None
        if not allow_expired and row["source_retirement_id"] is not None:
            if TraceRetirementRepository(self.session).detail_headers((id,)):
                raise self._expired()
        try:
            raw = row["canonical_batch"]
            if len(raw.encode()) > MAX_PIPELINE_BATCH_BYTES:
                raise ValueError("oversized pipeline batch")
            decoded = json.loads(raw)
            model = (
                StoredStableRecordingPipelineBatch
                if mode == "stable"
                else StoredRecordingPipelineBatch
            )
            if (
                isinstance(decoded, dict)
                and decoded.get("assessment_scope")
                != model.model_fields["assessment_scope"].default
            ):
                raise DomainError(
                    "CONFLICT", "Pipeline batch belongs to another preparation mode", 409
                )
            value = model.model_validate(decoded)
            if (
                canonical_trace(value) != raw
                or (
                    str(value.request.source.id),
                    str(value.event_id),
                    value.configuration.trace.consumer_id,
                    value.revision,
                    value.source_record_fingerprint,
                    value.source_count,
                    value.last_seq,
                    str(value.attestation_id),
                    value.attestation_fingerprint,
                    str(value.segment_set_id),
                    value.segment_set_fingerprint,
                    value.created_at,
                    value.fingerprint,
                )
                != (
                    row["id"],
                    row["event_id"],
                    row["consumer_id"],
                    row["revision"],
                    row["source_fingerprint"],
                    row["source_count"],
                    row["last_seq"],
                    row["attestation_id"],
                    row["attestation_fingerprint"],
                    row["segment_set_id"],
                    row["segment_set_fingerprint"],
                    utc(row["created_at"]),
                    row["fingerprint"],
                )
                or value.source_cutoff < utc(row["source_created_at"])
                or row["attested_record_id"] != row["id"]
                or row["segmented_attestation_id"] != row["attestation_id"]
            ):
                raise ValueError("pipeline batch metadata differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored pipeline batch is inconsistent", 503
            ) from None

    def append(
        self, value: StoredRecordingPipelineBatch | StoredStableRecordingPipelineBatch
    ) -> None:
        self.session.add(
            UsageRecordingPipelineBatchRow(
                id=str(value.request.source.id),
                event_id=str(value.event_id),
                consumer_id=value.configuration.trace.consumer_id,
                revision=value.revision,
                attestation_id=str(value.attestation_id),
                segment_set_id=str(value.segment_set_id),
                canonical_batch=canonical_trace(value),
                fingerprint=value.fingerprint,
                created_at=value.created_at,
            )
        )
