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
    record = UsageTraceRepository(db).get(proof.request.record_id)
    if (
        record is None
        or record.fingerprint != proof.request.expected_record_fingerprint
        or record.position.configuration != configuration
        or (record.position.revision, record.position.after_seq)
        != (cursor.revision, cursor.last_seq)
    ):
        raise DomainError("CONFLICT", "Coverage stream replay boundary differs", 409)
    anchor = record.after_trace.anchor.reference.seq if record.after_trace is not None else None
    return min(cursor.last_seq + 1, anchor) if anchor is not None else cursor.last_seq + 1
