"""Exact replay floor of an unfinished coverage stream, owned entirely by Lyra."""

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_stream_schemas import StreamSourceCursor
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConfiguration


def stream_source_floor(
    db: Session, configuration: UsageTraceConfiguration, cursor: StreamSourceCursor | None
) -> int:
    if cursor is None:
        return configuration.initial_after_seq + 1
    proof = TraceAttestationRepository(db).get(cursor.id)
    if (
        proof is None
        or StreamSourceCursor.of(proof) != cursor
        or proof.configuration_fingerprint != configuration.fingerprint
        or proof.consumer_id != configuration.consumer_id
    ):
        raise DomainError("CONFLICT", "Coverage stream source cursor differs", 409)
    record = UsageTraceRepository(db).source_reference_at(proof.request.record_id)
    if (
        record is None
        or record.record_fingerprint != proof.request.expected_record_fingerprint
        or record.configuration != configuration
        or (record.revision, record.after_seq) != (cursor.revision, cursor.last_seq)
    ):
        raise DomainError("CONFLICT", "Coverage stream replay boundary differs", 409)
    anchor = record.trace_anchor_seq
    return min(cursor.last_seq + 1, anchor) if anchor is not None else cursor.last_seq + 1
