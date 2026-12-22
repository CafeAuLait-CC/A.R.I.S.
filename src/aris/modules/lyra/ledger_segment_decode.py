"""Bounded decoded rows; SQL reuse requires an explicit read-only repeatable snapshot."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.orm import Session, SessionTransaction

from aris.modules.lyra.closed_ledger_schemas import ClosedLedgerBoundary
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, canonical_ledger
from aris.modules.lyra.ledger_segment_schemas import StoredLedgerSegment
from aris.modules.lyra.ledger_window_read import (
    MAX_LEDGER_WINDOW_SEGMENT_BYTES,
    MAX_LEDGER_WINDOW_SEGMENTS,
)

_SCOPE = "aris.lyra.verified_segment_decoding"
MAX_SNAPSHOT_QUERIES = 512


@dataclass
class _SegmentDecoding:
    transaction: SessionTransaction
    reuse_queries: bool = False
    records: dict[tuple[tuple[str, Any], ...], StoredLedgerSegment] = field(default_factory=dict)
    by_id: dict[UUID, StoredLedgerSegment] = field(default_factory=dict)
    queries: dict[tuple[str, str, int], StoredLedgerSegment | None] = field(default_factory=dict)
    heads: dict[str, tuple[UsageLedgerHead, datetime | None]] = field(default_factory=dict)
    boundaries: dict[str, str] = field(default_factory=dict)
    encoded_bytes: int = 0
    closed: bool = False

    def clear(self) -> None:
        self.records.clear()
        self.by_id.clear()
        self.queries.clear()
        self.heads.clear()
        self.boundaries.clear()
        self.encoded_bytes = 0
        self.closed = True

    def decode(
        self,
        row: dict[str, Any],
        validate: Callable[[dict[str, Any]], StoredLedgerSegment],
    ) -> StoredLedgerSegment:
        # Include all SQL metadata, not just ID/fingerprint; every call still
        # receives a newly read row, including its complete original JSON.
        key = tuple(sorted(row.items()))
        existing = self.records.get(key)
        if existing is not None:
            return existing
        result = validate(row)
        size = len(row["canonical_segment"].encode())
        if (
            len(self.records) < MAX_LEDGER_WINDOW_SEGMENTS
            and self.encoded_bytes + size <= MAX_LEDGER_WINDOW_SEGMENT_BYTES
        ):
            self.records[key] = result
            self.by_id[result.request.id] = result
            self.encoded_bytes += size
        return result


def decode_segment_row(
    session: Session,
    row: dict[str, Any],
    validate: Callable[[dict[str, Any]], StoredLedgerSegment],
) -> StoredLedgerSegment:
    scope = session.info.get(_SCOPE)
    if (
        isinstance(scope, _SegmentDecoding)
        and not scope.closed
        and scope.transaction is session.get_transaction()
        and scope.transaction.is_active
    ):
        return scope.decode(row, validate)
    return validate(row)


def _snapshot_scope(session: Session) -> _SegmentDecoding | None:
    scope = session.info.get(_SCOPE)
    if not isinstance(scope, _SegmentDecoding) or scope.closed:
        return None
    if scope.transaction is not session.get_transaction() or not scope.transaction.is_active:
        scope.clear()
        return None
    return scope if scope.reuse_queries else None


def snapshot_closed_boundary(
    session: Session,
    node_id: str,
    read: Callable[[], ClosedLedgerBoundary | None],
) -> ClosedLedgerBoundary | None:
    scope = _snapshot_scope(session)
    if scope is None:
        return read()
    if node_id in scope.boundaries:
        # Keep canonical bytes private: callers may mutate a returned DTO.
        return ClosedLedgerBoundary.model_validate_json(scope.boundaries[node_id])
    value = read()
    if value is not None:
        raw = canonical_ledger(value)
        size = len(raw.encode())
        if (
            _snapshot_scope(session) is scope
            and len(scope.boundaries) < MAX_SNAPSHOT_QUERIES
            and scope.encoded_bytes + size <= MAX_LEDGER_WINDOW_SEGMENT_BYTES
        ):
            scope.boundaries[node_id] = raw
            scope.encoded_bytes += size
    return value


def reused_segment(session: Session, id: UUID) -> StoredLedgerSegment | None:
    scope = _snapshot_scope(session)
    return scope.by_id.get(id) if scope is not None else None


def snapshot_ledger_head(
    session: Session, node_id: str, read: Callable[[], tuple[UsageLedgerHead, datetime | None]]
) -> tuple[UsageLedgerHead, datetime | None]:
    scope = _snapshot_scope(session)
    if scope is None:
        return read()
    if node_id in scope.heads:
        return scope.heads[node_id]
    value = read()
    if len(scope.heads) < MAX_SNAPSHOT_QUERIES:
        scope.heads[node_id] = value
    return value


def snapshot_segment_query(
    session: Session,
    key: tuple[str, str, int],
    read: Callable[[bool], StoredLedgerSegment | None],
) -> StoredLedgerSegment | None:
    scope = _snapshot_scope(session)
    if scope is None:
        return read(False)
    if key in scope.queries:
        return scope.queries[key]
    value = read(True)
    # Positive results share the existing bounded, fully validated row storage.
    if len(scope.queries) < MAX_SNAPSHOT_QUERIES and (
        value is None or scope.by_id.get(value.request.id) is value
    ):
        scope.queries[key] = value
    return value


@contextmanager
def segment_decoding_scope(session: Session, *, reuse_queries: bool = False) -> Iterator[None]:
    transaction = session.get_transaction()
    if transaction is None or not transaction.is_active:
        raise ValueError("segment decoding requires an existing owned transaction")
    if reuse_queries:
        if session.get_bind().dialect.name != "postgresql":
            raise ValueError("Segment row reuse requires a read-only repeatable snapshot")
        modes = session.execute(
            text(
                "SELECT current_setting('transaction_isolation'), "
                "current_setting('transaction_read_only')"
            )
        ).one()
        if modes != ("repeatable read", "on"):
            raise ValueError("Segment row reuse requires a read-only repeatable snapshot")
    previous = session.info.get(_SCOPE)
    scope = _SegmentDecoding(transaction, reuse_queries=reuse_queries)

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
        if isinstance(previous, _SegmentDecoding):
            previous.clear()
        raise
    finally:
        scope.clear()
        event.remove(session, "after_transaction_end", ended)
        if session.info.get(_SCOPE) is scope:
            session.info.pop(_SCOPE, None)
        if (
            isinstance(previous, _SegmentDecoding)
            and not previous.closed
            and previous.transaction is session.get_transaction()
            and previous.transaction.is_active
        ):
            session.info[_SCOPE] = previous
