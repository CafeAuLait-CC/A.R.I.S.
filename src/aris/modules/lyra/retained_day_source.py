"""Compact projections of exact reporting snapshots consulted by weekly maintenance."""

from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from threading import Lock
from uuid import UUID

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.day_provenance import (
    DaySnapshotProvenance,
    SharedCellInventory,
    original_shared_inventory,
)
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.session_occupancy import SessionOccupancyRule
from aris.modules.lyra.window_provenance import WindowSnapshotProvenance
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow
from aris.modules.vega.usage_archive_schemas import UsageArchiveFreeze


@dataclass(frozen=True)
class RetainedDaySource:
    snapshot_id: UUID
    query: UsageWindowQuery
    gpu_uuids: tuple[str, ...]
    ledger: UsageLedgerHead
    freeze: UsageArchiveFreeze
    shared_inventory: SharedCellInventory | None
    retired_unknown: bool

    @property
    def shared_count(self) -> int:
        return self.shared_inventory.count if self.shared_inventory else 0

    @property
    def earliest_shared_start(self) -> datetime | None:
        return self.shared_inventory.earliest_start if self.shared_inventory else None


# Only content-derived summaries of validated immutable live bodies are shared.
# The PK, node, owner, fingerprint and detail availability are reread on every call.
# Receipts and mutable seal coverage are always checked in the caller's transaction.
_live: OrderedDict[tuple[Engine | Connection, UUID, str, bool], RetainedDaySource] = OrderedDict()
_lock = Lock()


def retained_day_sources_in_transaction(
    db: Session,
    node_id: str,
    references: dict[UUID, tuple[UsageWindowQuery, str]],
    *,
    include_session_context: bool,
) -> dict[UUID, RetainedDaySource]:
    if len(references) > 14:
        raise ValueError("Select at most the original and current seven reporting days")
    repo = UsageWindowRepository(db)
    bindings = repo.retention_bindings(node_id, tuple(references))
    retired = (id for id, (_, live) in bindings.items() if not live)
    receipts = DayDetailRepository(db)
    day_headers = {
        id: header
        for batch in batched(retired, 8)
        for id, (_, header) in receipts.completed_batch(batch).items()
    }
    result = {}
    for id, (fingerprint, live) in bindings.items():
        query, expected = references[id]
        if fingerprint != expected or query.node_id != node_id or query.owner_id is not None:
            raise DomainError("CONFLICT", "Retention day has a different fixed source", 409)
        key = db.get_bind(), id, fingerprint, include_session_context
        with _lock:
            value = _live.get(key) if live else None
        if value is None:
            saved = day_headers.get(id) or repo.retained(id)
            if saved is None:
                raise DomainError("CONFLICT", "Retention snapshot is no longer available", 409)
            detailed = isinstance(saved, StoredUsageWindow)
            window = saved.window if isinstance(saved, StoredUsageWindow) else saved
            actual = (
                saved.fingerprint
                if isinstance(saved, StoredUsageWindow)
                else saved.snapshot_fingerprint
            )
            if actual != fingerprint or live != detailed:
                raise DomainError("CONFLICT", "Retention day changed during the read", 409)
            exclusive = window.configuration.trace.continuity.owner_accounting == "exclusive"
            inventory = (
                original_shared_inventory(saved)
                if isinstance(saved, StoredUsageWindow)
                else saved.shared_inventory
                if isinstance(saved, DaySnapshotProvenance)
                else None
            )
            value = RetainedDaySource(
                snapshot_id=id,
                query=window.query,
                gpu_uuids=window.configuration.gpu_uuids,
                ledger=window.ledger,
                freeze=daily_archive_freeze(saved, include_session_context=include_session_context),
                shared_inventory=inventory,
                retired_unknown=not live
                and inventory is None
                and exclusive
                and window.unknown_gpu_microseconds > 0,
            )
            if live:
                with _lock:
                    _live[key] = value
                    _live.move_to_end(key)
                    if len(_live) > 128:
                        _live.popitem(last=False)
        if value.query != query:
            raise DomainError("CONFLICT", "Retention day has a different fixed source", 409)
        result[id] = value
    return result


def unsealed_shared_days_in_transaction(
    db: Session, sources: Iterable[RetainedDaySource]
) -> frozenset[UUID]:
    required = {day.snapshot_id: day for day in sources if day.shared_count}
    if len(required) > 7:
        raise ValueError("Check one original reporting week at a time")
    if not required:
        return frozenset()
    rows = RetentionRepository(db).sealed_cell_keys(tuple(required))
    return frozenset(
        id
        for id, day in required.items()
        if SharedCellInventory.of(rows.get(id, ())) != day.shared_inventory
    )


def daily_archive_freeze(
    snapshot: StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance,
    *,
    include_session_context: bool,
) -> UsageArchiveFreeze:
    window = snapshot.window if isinstance(snapshot, StoredUsageWindow) else snapshot
    source = window.source
    query = window.query
    if source.read_at < query.end_at:
        raise DomainError("CONFLICT", "Daily archive was frozen before the day ended", 409)
    padding = timedelta(
        seconds=SessionOccupancyRule().maximum_interruption_seconds
        if include_session_context
        else 0
    )
    return UsageArchiveFreeze(
        source=source.query,
        start_at=query.start_at - padding,
        end_at=min(query.end_at + padding, source.read_at),
        read_at=source.read_at,
        through_seq=source.highest_committed_seq,
    )
