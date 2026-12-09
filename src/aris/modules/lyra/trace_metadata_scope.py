"""Short-lived validated metadata reads in one explicit PostgreSQL snapshot."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.orm import Session, SessionTransaction

from aris.modules.lyra.trace_attestation_schemas import StoredTraceAttestation
from aris.modules.lyra.trace_consumer_schemas import StoredTraceConsumption

MAX_TRACE_METADATA_ROWS = 128
MAX_TRACE_METADATA_BYTES = 16 * 1024 * 1024
_SCOPE = "aris.lyra.verified_trace_metadata"


@dataclass
class _TraceMetadata:
    transaction: SessionTransaction
    traces: dict[UUID, StoredTraceConsumption] = field(default_factory=dict)
    attestations: dict[UUID, StoredTraceAttestation] = field(default_factory=dict)
    by_record: dict[UUID, UUID] = field(default_factory=dict)
    encoded_bytes: int = 0
    closed: bool = False

    def room(self, size: int) -> bool:
        return (
            not self.closed
            and len(self.traces) + len(self.attestations) < MAX_TRACE_METADATA_ROWS
            and self.encoded_bytes + size <= MAX_TRACE_METADATA_BYTES
        )

    def clear(self) -> None:
        self.traces.clear()
        self.attestations.clear()
        self.by_record.clear()
        self.encoded_bytes = 0
        self.closed = True


def _snapshot(session: Session) -> _TraceMetadata | None:
    scope = session.info.get(_SCOPE)
    if not isinstance(scope, _TraceMetadata) or scope.closed:
        return None
    if scope.transaction is not session.get_transaction() or not scope.transaction.is_active:
        scope.clear()
        return None
    return scope


def reused_trace_metadata(session: Session, id: UUID) -> StoredTraceConsumption | None:
    scope = _snapshot(session)
    return scope.traces.get(id) if scope is not None else None


def retain_trace_metadata(session: Session, value: StoredTraceConsumption, canonical: str) -> None:
    scope = _snapshot(session)
    if scope is None or value.request.id in scope.traces:
        return
    encoded_bytes = len(canonical.encode())
    if scope.room(encoded_bytes):
        scope.traces[value.request.id] = value
        scope.encoded_bytes += encoded_bytes


def reused_attestation_metadata(
    session: Session, id: UUID, *, by_record: bool
) -> StoredTraceAttestation | None:
    scope = _snapshot(session)
    if scope is None:
        return None
    key = scope.by_record.get(id) if by_record else id
    return scope.attestations.get(key) if key is not None else None


def retain_attestation_metadata(
    session: Session, value: StoredTraceAttestation, canonical: str
) -> None:
    scope = _snapshot(session)
    if scope is None or value.request.id in scope.attestations:
        return
    encoded_bytes = len(canonical.encode())
    if scope.room(encoded_bytes):
        scope.attestations[value.request.id] = value
        scope.by_record[value.request.record_id] = value.request.id
        scope.encoded_bytes += encoded_bytes


@contextmanager
def trace_metadata_scope(session: Session) -> Iterator[None]:
    transaction = session.get_transaction()
    if transaction is None:
        raise ValueError("Trace metadata reuse requires an existing owned transaction")
    if session.get_bind().dialect.name != "postgresql":
        raise ValueError("Trace metadata reuse requires a read-only repeatable snapshot")
    modes = session.execute(
        text(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only')"
        )
    ).one()
    if modes != ("repeatable read", "on"):
        raise ValueError("Trace metadata reuse requires a read-only repeatable snapshot")
    previous = session.info.get(_SCOPE)
    scope = _TraceMetadata(transaction)

    def ended(db: Session, ended_transaction: SessionTransaction) -> None:
        if ended_transaction is transaction:
            scope.clear()
            if db.info.get(_SCOPE) is scope:
                db.info.pop(_SCOPE, None)

    event.listen(session, "after_transaction_end", ended)
    session.info[_SCOPE] = scope
    try:
        yield
    except BaseException:
        if isinstance(previous, _TraceMetadata):
            previous.clear()
        raise
    finally:
        scope.clear()
        event.remove(session, "after_transaction_end", ended)
        if session.info.get(_SCOPE) is scope:
            session.info.pop(_SCOPE, None)
        if (
            isinstance(previous, _TraceMetadata)
            and not previous.closed
            and previous.transaction is session.get_transaction()
            and previous.transaction.is_active
        ):
            session.info[_SCOPE] = previous
