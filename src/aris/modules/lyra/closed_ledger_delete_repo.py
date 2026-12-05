"""Bounded FK closure of an old verified segment prefix; no Core-owned SQL."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    LargeBinary,
    String,
    Table,
    cast,
    exists,
    func,
    literal,
    literal_column,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.db import Base
from aris.core.time import utc
from aris.modules.lyra.ledger_repo import UsageLedgerRepository, inconsistent
from aris.modules.lyra.ledger_schemas import UsagePostingRequest
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.ledger_segment_schemas import StoredLedgerSegment, ledger_entry_index
from aris.modules.lyra.models import LedgerSegmentRow, UsageLedgerEntryRow, UsageLedgerOperationRow

# Exact row keys for short-lived deletion authority. These rows are removed in
# the same transaction, never retained as a per-entry historical archive.
DELETE_KEYS = {
    "usage_ledger_entry_retirements": "entry_id",
    "usage_ledger_operation_retirements": "operation_id",
    "usage_acceptance_retirements": "key",
    "usage_derivation_retirements": "derivation_id",
    "usage_recording_jobs": "id",
    "usage_run_recordings": "id",
    "usage_recording_receipt_order": "receipt_id",
    "usage_stable_recording_links": "operation_id",
    "usage_stable_window_acceptances": "key",
    "usage_stable_dispatch_states": "key",
    "usage_stable_window_plans": "key",
    "usage_derivations": "id",
    "usage_ledger_claims": "entry_id",
    "usage_ledger_segments": "id",
    "usage_ledger_entries": "id",
    "usage_ledger_operations": "id",
}
MAX_CLOSURE_ENTRIES = 1024
MAX_CLOSURE_OPERATIONS = 2048


@dataclass(frozen=True)
class ClosedDeletionPlan:
    segments: tuple[StoredLedgerSegment, ...]
    entries: tuple[UUID, ...]
    operations: tuple[UUID, ...]
    rows: dict[str, tuple[dict[str, Any], ...]]


def _rows(
    db: Session, name: str, condition: Any, *, limit: int = 4096
) -> tuple[dict[str, Any], ...]:
    table = Base.metadata.tables[name]
    encoded: Any = literal(0)
    for column in table.c:
        if isinstance(column.type, String):
            size = (
                func.octet_length(column)
                if db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )
            encoded = encoded + func.coalesce(size, 0)
    count, size = db.execute(
        select(func.count(), func.coalesce(func.sum(encoded), 0)).where(condition)
    ).one()
    if count > limit or size > 16 * 1024 * 1024:
        raise DomainError(
            "USAGE_SOURCE_TOO_LARGE", "Closed dependency metadata exceeds its budget", 503
        )
    rows = db.execute(select(table).where(condition).limit(limit + 1)).mappings().all()
    if (
        len(rows) != count
        or sum(len(v.encode()) for row in rows for v in row.values() if isinstance(v, str))
        > 16 * 1024 * 1024
    ):
        raise DomainError(
            "USAGE_SOURCE_TOO_LARGE", "Closed ledger dependency batch is too large", 503
        )
    return tuple(dict(row) for row in rows)


def table(name: str) -> Table:
    if name not in DELETE_KEYS:
        raise ValueError("Only explicitly owned Lyra closure tables are allowed")
    return Base.metadata.tables[name]


def select_closed_prefix(
    db: Session,
    node_id: str,
    before: int,
    sealed_before: datetime,
    protected_since: datetime,
    covered_since: datetime,
) -> tuple[StoredLedgerSegment, ...]:
    ids = tuple(
        db.scalars(
            select(LedgerSegmentRow.id)
            .where(
                LedgerSegmentRow.node_id == node_id,
                LedgerSegmentRow.last_revision > before,
                LedgerSegmentRow.tail_entry_id.is_not(None),
            )
            .order_by(LedgerSegmentRow.first_revision)
            .limit(8)
        )
    )
    segments: list[StoredLedgerSegment] = []
    target = before + 1
    for id in ids:
        value = LedgerSegmentRepository(db).get(UUID(id))
        if value is None or value.entries[0].revision != target:
            raise inconsistent()
        if len(value.entries) > 128:
            raise DomainError(
                "CLOSED_BOUNDARY_TOO_LARGE",
                "Retirement requires segments of at most 128 entries",
                409,
            )
        if any(e.start_at < covered_since for e in value.entries):
            raise DomainError(
                "CLOSED_SUMMARY_MISSING", "An earlier interval has no verified daily summaries", 409
            )
        if any(e.end_at > sealed_before or e.recorded_at >= protected_since for e in value.entries):
            break
        segments.append(value)
        target = value.request.target.revision + 1
    if not segments:
        return ()
    selected = segments[:1]
    while True:
        entry_ids = tuple(str(e.entry_id) for s in selected for e in s.entries)
        through = selected[-1].request.target.revision
        later = db.scalar(
            select(func.max(UsageLedgerEntryRow.revision)).where(
                UsageLedgerEntryRow.target_id.in_(entry_ids), UsageLedgerEntryRow.revision > through
            )
        )
        if later is None:
            return tuple(selected)
        covering = next(
            (i for i, s in enumerate(segments) if s.request.target.revision >= later), None
        )
        if covering is None:
            raise DomainError(
                "CLOSED_REVERSAL_PINNED",
                "A newer reversal still needs this original measurement",
                409,
            )
        selected = segments[: covering + 1]


def deletion_plan(
    db: Session, segments: tuple[StoredLedgerSegment, ...], *, protected_since: datetime
) -> ClosedDeletionPlan:
    indexes = tuple(e for s in segments for e in s.entries)
    if not indexes or len(indexes) > MAX_CLOSURE_ENTRIES:
        raise ValueError("Expected one bounded nonempty segment prefix")
    ledger = UsageLedgerRepository(db)
    originals = {}
    for offset in range(0, len(indexes), 128):
        originals.update(ledger.entries(tuple(e.entry_id for e in indexes[offset : offset + 128])))
    for entry in indexes:
        original = originals.get(entry.entry_id)
        if (
            original is None
            or ledger_entry_index(
                original,
                include_posting_context=entry.posting_configuration_fingerprint is not None,
            )
            != entry
        ):
            raise inconsistent()
    ids = tuple(str(e.entry_id) for e in indexes)
    links = table("usage_stable_recording_links")
    operations = UsageLedgerOperationRow.__table__
    # Include ordinary direct-post operations as well as stable/run links.
    column = operations.c.canonical_result
    contains_entry: Any
    if db.get_bind().dialect.name == "postgresql":
        # Expression GIN on precisely this -> expression keeps reverse lookup
        # independent of lifetime operation count, including newer pins.
        contains_entry = (
            cast(column, JSONB).op("->")(literal_column("'entries'")).op("?|")(array(ids))
        )
    else:
        members = func.json_each(column, "$.entries").table_valued("value")
        contains_entry = exists(select(members.c.value).where(members.c.value.in_(ids)))
    linked_rows = _rows(db, links.name, links.c.entry_id.in_(ids), limit=MAX_CLOSURE_OPERATIONS)
    reversed_ids = tuple(
        db.scalars(select(operations.c.id).where(contains_entry).limit(MAX_CLOSURE_OPERATIONS + 1))
    )
    selected_ids = {r["operation_id"] for r in linked_rows} | set(reversed_ids)
    if len(reversed_ids) > MAX_CLOSURE_OPERATIONS or len(selected_ids) > MAX_CLOSURE_OPERATIONS:
        raise DomainError(
            "USAGE_SOURCE_TOO_LARGE", "Too many operations reference the closed prefix", 503
        )
    op_rows = _rows(
        db,
        "usage_ledger_operations",
        operations.c.id.in_(tuple(sorted(selected_ids))),
        limit=MAX_CLOSURE_OPERATIONS,
    )
    if any(utc(r["created_at"]) >= protected_since for r in op_rows):
        raise DomainError(
            "CLOSED_OPERATION_PINNED", "A retained operation still references the old prefix", 409
        )
    op_ids = tuple(str(r["id"]) for r in op_rows)
    decoded = ledger.operations(tuple(UUID(id) for id in op_ids)) if len(op_ids) <= 128 else {}
    if len(op_ids) > 128:
        for offset in range(0, len(op_ids), 128):
            decoded.update(
                ledger.operations(tuple(UUID(id) for id in op_ids[offset : offset + 128]))
            )
    if any(not set(str(e) for e in op.receipt.entries) <= set(ids) for op in decoded.values()):
        raise DomainError(
            "CLOSED_OPERATION_PINNED", "An operation spans the retained boundary", 409
        )
    result: dict[str, tuple[dict[str, Any], ...]] = {"usage_ledger_operations": op_rows}
    result["usage_stable_recording_links"] = _rows(db, links.name, links.c.operation_id.in_(op_ids))
    if any(r["entry_id"] not in ids for r in result[links.name]):
        raise DomainError(
            "CLOSED_OPERATION_PINNED", "Stable evidence spans the retained boundary", 409
        )
    keys = tuple(r["window_key"] for r in result[links.name])
    runs = table("usage_run_recordings")
    result[runs.name] = _rows(db, runs.name, runs.c.ledger_operation_id.in_(op_ids))
    derivations = set(r["derivation_id"] for r in result[runs.name])
    derivations.update(
        str(op.request.derivation_id)
        for op in decoded.values()
        if isinstance(op.request, UsagePostingRequest)
    )
    caps = table("usage_derivation_retirements")
    result[caps.name] = _rows(db, caps.name, caps.c.operation_id.in_(op_ids))
    derivations.update(r["derivation_id"] for r in result[caps.name])
    derivations.update(
        str(e.source_derivation_id) for e in indexes if e.source_derivation_id is not None
    )
    requested_derivation = (
        cast(operations.c.canonical_request, JSONB).op("->>")(literal_column("'derivation_id'"))
        if db.get_bind().dialect.name == "postgresql"
        else func.json_extract(operations.c.canonical_request, "$.derivation_id")
    )
    reused = db.scalar(
        select(operations.c.id)
        .where(requested_derivation.in_(tuple(derivations)), operations.c.id.not_in(op_ids))
        .limit(1)
    )
    retired_ops = table("usage_ledger_operation_retirements")
    reused_retired = db.scalar(
        select(retired_ops.c.operation_id)
        .where(
            retired_ops.c.derivation_id.in_(tuple(derivations)),
            retired_ops.c.operation_id.not_in(op_ids),
        )
        .limit(1)
    )
    if reused is not None or reused_retired is not None:
        raise DomainError(
            "CLOSED_DERIVATION_PINNED", "A retained operation still needs this derivation", 409
        )
    jobs = table("usage_recording_jobs")
    active = _rows(
        db,
        jobs.name,
        jobs.c.state.in_(("queued", "running")) & jobs.c.id.in_(op_ids),
        limit=128,
    )
    if active:
        raise DomainError(
            "CLOSED_JOB_PINNED", "An active recording job still needs the old prefix", 409
        )
    result[jobs.name] = _rows(
        db, jobs.name, or_(jobs.c.recording_id.in_(op_ids), jobs.c.id.in_(op_ids))
    )
    if any(r["state"] != "completed" or r["lease_token"] is not None for r in result[jobs.name]):
        raise DomainError(
            "CLOSED_JOB_PINNED", "Only terminal completed recording jobs may exit", 409
        )
    conditions = {
        "usage_ledger_entry_retirements": ("entry_id", ids),
        "usage_ledger_operation_retirements": ("operation_id", op_ids),
        "usage_acceptance_retirements": ("key", keys),
        "usage_stable_window_acceptances": ("key", keys),
        "usage_derivations": ("id", tuple(derivations)),
        "usage_ledger_claims": ("entry_id", ids),
        "usage_ledger_entries": ("id", ids),
        "usage_ledger_segments": ("id", tuple(str(s.request.id) for s in segments[:-1])),
        "usage_recording_receipt_order": (
            "receipt_id",
            op_ids + tuple(r["id"] for r in result[runs.name]),
        ),
    }
    for name, (key, values) in conditions.items():
        result[name] = _rows(db, name, table(name).c[key].in_(values))
    # Complete old plans retain only one witness, but it still contains source
    # observations. Remove them once every acceptance/job child has exited.
    accepted = table("usage_stable_window_acceptances")
    plans = table("usage_stable_window_plans")
    run_ids = tuple(r["run_id"] for r in result[accepted.name])
    result[plans.name] = _rows(
        db,
        plans.name,
        (plans.c.node_id == segments[0].configuration.node_id)
        & plans.c.run_id.in_(run_ids)
        & plans.c.closed.is_(True)
        & (plans.c.next_window == plans.c.planned_windows)
        & (plans.c.updated_at < protected_since)
        & ~exists(
            select(accepted.c.key).where(
                accepted.c.node_id == plans.c.node_id,
                accepted.c.run_id == plans.c.run_id,
                accepted.c.key.not_in(keys),
            )
        ),
        limit=128,
    )
    dispatch = table("usage_stable_dispatch_states")
    result[dispatch.name] = _rows(
        db, dispatch.name, dispatch.c.key.in_(tuple(r["key"] for r in result[plans.name]))
    )
    return ClosedDeletionPlan(
        segments, tuple(e.entry_id for e in indexes), tuple(UUID(id) for id in op_ids), result
    )
