"""Bounded identity-row reuse inside one database-enforced immutable read snapshot."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, SessionTransaction

from aris.core.access.history_schemas import HistoricalMappingValue, MappingHistoryEntry

MAX_SNAPSHOT_MAPPING_KEYS = 32
MAX_SNAPSHOT_MAPPING_ROWS = 2048
MAX_SNAPSHOT_USER_HISTORY = 256
_SCOPE = "aris.identity.mapping_snapshot_reads"
MappingKey = tuple[str, str]


@dataclass
class MappingSnapshotReads:
    transaction: SessionTransaction
    revision_read: bool = False
    revision: int | None = None
    current: dict[MappingKey, HistoricalMappingValue | None] = field(default_factory=dict)
    latest: dict[MappingKey, MappingHistoryEntry | None] = field(default_factory=dict)
    history: dict[MappingKey, tuple[dict[str, Any], ...] | None] = field(default_factory=dict)
    rows: int = 0


def mapping_snapshot_reads(session: Session) -> MappingSnapshotReads | None:
    value = session.info.get(_SCOPE)
    return (
        value
        if (
            isinstance(value, MappingSnapshotReads)
            and value.transaction is session.get_transaction()
        )
        else None
    )


@contextmanager
def mapping_snapshot_scope(session: Session) -> Iterator[None]:
    if session.get_bind().dialect.name != "postgresql":
        yield
        return
    modes = session.execute(
        text(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only')"
        )
    ).one()
    if modes != ("repeatable read", "on"):
        raise ValueError("Identity snapshot reuse requires a read-only repeatable snapshot")
    transaction = session.get_transaction()
    assert transaction is not None
    previous = session.info.get(_SCOPE)
    session.info[_SCOPE] = MappingSnapshotReads(transaction)
    try:
        yield
    finally:
        if previous is None:
            session.info.pop(_SCOPE, None)
        else:
            session.info[_SCOPE] = previous
