"""Lyra-owned SQL; mutable claims cannot invent a known-empty historical ledger."""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, exists, func, literal, or_, select, text, true, update
from sqlalchemy.orm import Session, aliased

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.closed_ledger_schemas import expired_ledger_detail
from aris.modules.lyra.entry_retirement_repo import LedgerEntryRetirementRepository
from aris.modules.lyra.ledger_entry_decode import decode_ledger_entry
from aris.modules.lyra.ledger_plan import ActiveUsageMeasurement, LedgerCoverage, MeasuredWindow
from aris.modules.lyra.ledger_schemas import (
    MAX_LEDGER_BYTES,
    PostedMeasurement,
    ReversedMeasurement,
    StoredUsageOperation,
    UsageLedgerEntry,
    UsageLedgerHead,
    UsageLedgerReceipt,
    UsageOperationRequest,
    UsagePostingRequest,
    UsageReversalRequest,
    canonical_ledger,
    ledger_fingerprint,
    measurement_key,
    operation_request_adapter,
)
from aris.modules.lyra.ledger_segment_decode import snapshot_ledger_head
from aris.modules.lyra.models import (
    UsageLedgerClaim,
    UsageLedgerEntryRow,
    UsageLedgerOperationRow,
    UsageLedgerState,
)
from aris.modules.lyra.operation_retirement_repo import LedgerOperationRetirementRepository
from aris.modules.lyra.recorded_usage import MAX_REPORT_BYTES, MAX_REPORT_ENTRIES

MAX_OPERATION_HEAD_BYTES = 2 * 1024 * 1024


def inconsistent() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Stored usage ledger is inconsistent", 503)


class UsageLedgerRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def retained_anchor(self, node_id: str) -> UsageLedgerHead | None:
        boundary = ClosedLedgerRepository(self.session).boundary(node_id)
        return boundary.segment.head if boundary is not None else None

    def require_head(
        self, head: UsageLedgerHead, *, read_at: datetime | None = None
    ) -> datetime | None:
        boundary = ClosedLedgerRepository(self.session).boundary(head.node_id)
        if boundary is not None and head.revision <= boundary.segment.head.revision:
            if head != boundary.segment.head:
                raise expired_ledger_detail()
            at = boundary.segment.last_recorded_at
        elif head.revision:
            point = self.revision(head.node_id, head.revision)
            if point is None or point.fingerprint != head.fingerprint:
                raise DomainError("CONFLICT", "Ledger snapshot has different content", 409)
            at = point.recorded_at
        else:
            return None
        if read_at is not None and at > read_at:
            raise DomainError("VALIDATION_ERROR", "Ledger snapshot exceeds its data time", 422)
        return at

    def lock(self, kind: str, key: str, *, timeout_ms: int | None = 1000) -> None:
        if timeout_ms is not None and (type(timeout_ms) is not int or not 1 <= timeout_ms <= 10000):
            raise ValueError("Ledger locks require a bounded timeout or an inherited caller budget")
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            number = int.from_bytes(
                hashlib.sha256(
                    b"aris.lyra.ledger.lock\x00" + kind.encode() + b"\x00" + key.encode()
                ).digest()[:8],
                signed=True,
            )
            if timeout_ms is not None:
                self.session.execute(
                    text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": f"{timeout_ms}ms"},
                )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": number})
        elif dialect != "sqlite":
            raise RuntimeError("unsupported usage ledger database")

    def lock_operations(self, operation_ids: tuple[UUID, ...]) -> None:
        """Acquire the same bounded operation gates in UUID order, in one round trip.

        The caller owns the existing lock/statement/transaction budgets. The
        ordered, non-flattened subquery precedes volatile lock evaluation; it
        preserves the order used by the single-operation writer gates.
        """
        if len(operation_ids) > 2048 or len(set(operation_ids)) != len(operation_ids):
            raise ValueError("Operation locking requires a bounded distinct set")
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql" and operation_ids:
            keys = [
                int.from_bytes(
                    hashlib.sha256(
                        b"aris.lyra.ledger.lock\x00operation\x00" + str(id).encode()
                    ).digest()[:8],
                    signed=True,
                )
                for id in sorted(operation_ids, key=str)
            ]
            self.session.execute(
                text(
                    "SELECT pg_advisory_xact_lock(ordered.key) FROM "
                    "(SELECT requested.key FROM unnest(CAST(:keys AS bigint[])) "
                    "WITH ORDINALITY AS requested(key,position) "
                    "ORDER BY requested.position OFFSET 0) AS ordered"
                ),
                {"keys": keys},
            ).all()
        elif dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError("unsupported usage ledger database")

    @staticmethod
    def _entry(row: dict[str, Any]) -> UsageLedgerEntry:
        return decode_ledger_entry(row)

    def _decoded_entries(
        self,
        rows: tuple[dict[str, Any], ...],
        *,
        max_bytes: int,
        max_entry_bytes: int | None = None,
    ) -> tuple[UsageLedgerEntry, ...]:
        result, consumed = [], 0
        for offset in range(0, len(rows), 128):
            batch = rows[offset : offset + 128]
            ids = tuple(
                UUID(row["id"])
                for row in batch
                if row["canonical_entry"].startswith(
                    '{"assessment_scope":"retired_ledger_measurement"'
                )
            )
            restored = LedgerEntryRetirementRepository(self.session).get_many(ids) if ids else {}
            for row in batch:
                saved = restored.get(UUID(row["id"]))
                entry = saved.original if saved is not None else self._entry(row)
                size = len(canonical_ledger(entry).encode())
                consumed += size
                if consumed > max_bytes or (max_entry_bytes is not None and size > max_entry_bytes):
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE", "Split original ledger entry dependencies", 503
                    )
                result.append(entry)
        return tuple(result)

    def _one(self, statement: Any) -> UsageLedgerEntry | None:
        row = self.session.execute(statement).mappings().one_or_none()
        return (
            self._decoded_entries((dict(row),), max_bytes=MAX_LEDGER_BYTES)[0]
            if row is not None
            else None
        )

    def entry(self, entry_id: UUID) -> UsageLedgerEntry | None:
        return self._one(
            select(*UsageLedgerEntryRow.__table__.c).where(UsageLedgerEntryRow.id == str(entry_id))
        )

    def revision(self, node_id: str, revision: int) -> UsageLedgerEntry | None:
        return self._one(
            select(*UsageLedgerEntryRow.__table__.c).where(
                UsageLedgerEntryRow.node_id == node_id, UsageLedgerEntryRow.revision == revision
            )
        )

    def require_open_day_heads(self, node_id: str, heads: tuple[UsageLedgerHead, ...]) -> None:
        """Verify day anchors newer than the boundary already read in this transaction."""
        if len(heads) > 7 or any(head.node_id != node_id or not head.revision for head in heads):
            raise ValueError("Expected at most seven historical day heads for one node")
        if not heads:
            return
        revisions = {head.revision for head in heads}
        row = UsageLedgerEntryRow
        rows = self.session.execute(
            select(*row.__table__.c).where(row.node_id == node_id, row.revision.in_(revisions))
        ).mappings()
        # The single-head verifier applies its byte limit to each original,
        # including originals reconstructed from compact retirement receipts.
        originals = tuple(dict(value) for value in rows)
        try:
            points = self._decoded_entries(
                originals,
                max_bytes=len(revisions) * MAX_LEDGER_BYTES,
                max_entry_bytes=MAX_LEDGER_BYTES,
            )
        except DomainError as error:
            if error.code != "USAGE_SOURCE_TOO_LARGE" or len(originals) <= 1:
                raise
            # Large retirement proofs can fit the original per-point budget separately.
            points = tuple(
                self._decoded_entries((value,), max_bytes=MAX_LEDGER_BYTES)[0]
                for value in originals
            )
        found = {point.revision: point.fingerprint for point in points}
        if any(
            head.revision not in found or found[head.revision] != head.fingerprint for head in heads
        ):
            raise DomainError("CONFLICT", "Ledger snapshot has different content", 409)

    def entries(self, entry_ids: tuple[UUID, ...]) -> dict[UUID, UsageLedgerEntry]:
        if len(entry_ids) > 128 or len(set(entry_ids)) != len(entry_ids):
            raise ValueError("ledger boundaries require at most 128 unique IDs")
        if not entry_ids:
            return {}
        ids = tuple(str(i) for i in entry_ids)
        sizes = self.session.execute(
            select(UsageLedgerEntryRow.id, func.length(UsageLedgerEntryRow.canonical_entry)).where(
                UsageLedgerEntryRow.id.in_(ids)
            )
        ).all()
        if sum(r[1] for r in sizes) > 2 * 1024 * 1024:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Ledger boundaries exceed their budget", 503
            )
        rows = self.session.execute(
            select(*UsageLedgerEntryRow.__table__.c).where(
                UsageLedgerEntryRow.id.in_(tuple(r[0] for r in sizes))
            )
        ).mappings()
        return {
            value.id: value
            for value in self._decoded_entries(
                tuple(dict(row) for row in rows), max_bytes=2 * 1024 * 1024
            )
        }

    def measured(self, key: str) -> UsageLedgerEntry | None:
        return self._one(
            select(*UsageLedgerEntryRow.__table__.c).where(
                UsageLedgerEntryRow.measurement_key == key
            )
        )

    def overlapping_reversal(
        self, window: MeasuredWindow, *, independent: bool
    ) -> UsageLedgerEntry | None:
        """Only a different owner under the same verified shared timing may ignore a reversal."""
        statement = (
            select(*UsageLedgerEntryRow.__table__.c)
            .where(
                UsageLedgerEntryRow.kind == "reversal",
                UsageLedgerEntryRow.gpu_uuid == window.gpu_uuid,
                UsageLedgerEntryRow.start_at < window.end_at,
                UsageLedgerEntryRow.end_at > window.start_at,
            )
            .order_by(UsageLedgerEntryRow.recorded_at, UsageLedgerEntryRow.id)
            .limit(129 if independent else 1)
        )
        rows = tuple(dict(row) for row in self.session.execute(statement).mappings())
        if len(rows) > 128:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split reversal dependencies", 503)
        entries = self._decoded_entries(
            rows, max_bytes=len(rows) * MAX_LEDGER_BYTES, max_entry_bytes=MAX_LEDGER_BYTES
        )
        targets = self.entries(
            tuple(
                entry.details.target_id
                for entry in entries
                if isinstance(entry.details, ReversedMeasurement)
            )
        )
        for entry in entries:
            if not isinstance(entry.details, ReversedMeasurement):
                raise inconsistent()
            target = targets.get(entry.details.target_id)
            if (
                target is None
                or not isinstance(target.details, PostedMeasurement)
                or target.fingerprint != entry.details.target_fingerprint
                or MeasuredWindow.model_validate(
                    target.details.measurement.model_dump(include=set(MeasuredWindow.model_fields))
                )
                != entry.details.measurement
            ):
                raise inconsistent()
            reversed_window = entry.details.measurement
            if (
                not independent
                or entry.node_id != window.node_id
                or reversed_window.owner_id == window.owner_id
                or reversed_window.timing_fingerprint != window.timing_fingerprint
            ):
                return entry
        return None

    def head(self, node_id: str) -> UsageLedgerHead:
        return self.head_point(node_id)[0]

    def head_point(self, node_id: str) -> tuple[UsageLedgerHead, datetime | None]:
        """Return the verified head and the recording time of that exact revision."""
        return snapshot_ledger_head(self.session, node_id, lambda: self._head(node_id))

    def _head(self, node_id: str) -> tuple[UsageLedgerHead, datetime | None]:
        # One statement snapshot is essential under READ COMMITTED: a new
        # posting must not land between reading the mutable pointer and its tail.
        last = (
            select(*UsageLedgerEntryRow.__table__.c)
            .where(UsageLedgerEntryRow.node_id == node_id)
            .order_by(UsageLedgerEntryRow.revision.desc())
            .limit(1)
            .subquery()
        )
        one = select(literal(1).label("one")).subquery()
        row = (
            self.session.execute(
                select(
                    UsageLedgerState.node_id.label("_state_node"),
                    UsageLedgerState.revision.label("_state_revision"),
                    UsageLedgerState.fingerprint.label("_state_fingerprint"),
                    *last.c,
                )
                .select_from(one)
                .outerjoin(UsageLedgerState, UsageLedgerState.node_id == node_id)
                .outerjoin(last, true())
            )
            .mappings()
            .one()
        )
        tail = (
            self._decoded_entries((dict(row),), max_bytes=MAX_LEDGER_BYTES)[0]
            if row["id"] is not None
            else None
        )
        if row["_state_node"] is None and tail is None:
            if ClosedLedgerRepository(self.session).boundary(node_id) is not None:
                raise inconsistent()
            return UsageLedgerHead(node_id=node_id, revision=0), None
        if tail is None:
            boundary = ClosedLedgerRepository(self.session).boundary(node_id)
            if boundary is not None and (row["_state_revision"], row["_state_fingerprint"]) == (
                boundary.segment.head.revision,
                boundary.segment.head.fingerprint,
            ):
                return boundary.segment.head, boundary.segment.last_recorded_at
        if (
            row["_state_node"] is None
            or tail is None
            or (row["_state_revision"], row["_state_fingerprint"])
            != (tail.revision, tail.fingerprint)
        ):
            raise inconsistent()
        return (
            UsageLedgerHead(node_id=node_id, revision=tail.revision, fingerprint=tail.fingerprint),
            tail.recorded_at,
        )

    def prefix(self, head: UsageLedgerHead) -> tuple[UsageLedgerEntry, ...]:
        """Load a bounded immutable prefix, never today's mutable claim projection."""
        return self._prefix_after(head, self.retained_anchor(head.node_id))

    def report_prefix(
        self, node_id: str, start_at: datetime, snapshot: UsageLedgerHead | None
    ) -> tuple[UsageLedgerHead, tuple[UsageLedgerEntry, ...]]:
        boundary = ClosedLedgerRepository(self.session).retained_report_boundary(node_id, start_at)
        current = self.head(node_id)
        head = snapshot or current
        if head.node_id != node_id or head.revision > current.revision:
            raise DomainError("CONFLICT", "Usage snapshot has not been committed", 409)
        return head, self._prefix_after(head, boundary.segment.head if boundary else None)

    def _prefix_after(
        self, head: UsageLedgerHead, anchor: UsageLedgerHead | None
    ) -> tuple[UsageLedgerEntry, ...]:
        if anchor is not None and anchor.node_id != head.node_id:
            raise inconsistent()
        before = anchor.revision if anchor is not None else 0
        if head.revision < before or (
            anchor is not None and head.revision == before and anchor != head
        ):
            raise expired_ledger_detail()
        if head.revision - before > MAX_REPORT_ENTRIES:
            raise DomainError(
                "USAGE_REPORT_TOO_LARGE", "Usage snapshot exceeds the report budget", 503
            )
        scope = (
            UsageLedgerEntryRow.node_id == head.node_id,
            UsageLedgerEntryRow.revision > before,
            UsageLedgerEntryRow.revision <= head.revision,
        )
        bounds = (
            select(
                func.count().label("total"),
                func.coalesce(func.sum(func.length(UsageLedgerEntryRow.canonical_entry)), 0).label(
                    "bytes"
                ),
            )
            .where(*scope)
            .subquery()
        )
        expected = head.revision - before
        # An outer join keeps the bounded metadata even when the database must
        # withhold oversized bodies or the requested suffix is empty.
        rows = (
            self.session.execute(
                select(bounds.c.total, bounds.c.bytes, *UsageLedgerEntryRow.__table__.c)
                .select_from(bounds)
                .outerjoin(
                    UsageLedgerEntryRow,
                    and_(*scope, bounds.c.total == expected, bounds.c.bytes <= MAX_REPORT_BYTES),
                )
                .order_by(UsageLedgerEntryRow.revision)
                .limit(MAX_REPORT_ENTRIES + 1)
            )
            .mappings()
            .all()
        )
        if not rows or rows[0]["total"] != expected:
            raise inconsistent()
        if rows[0]["bytes"] > MAX_REPORT_BYTES:
            raise DomainError(
                "USAGE_REPORT_TOO_LARGE", "Usage snapshot exceeds the report budget", 503
            )
        originals = tuple(dict(row) for row in rows if row["id"] is not None)
        if len(originals) != expected:
            raise inconsistent()
        return self._decoded_entries(originals, max_bytes=MAX_REPORT_BYTES)

    def operation(
        self, operation_id: UUID, *, duplicate: bool = True
    ) -> StoredUsageOperation | None:
        row = (
            self.session.execute(
                select(*UsageLedgerOperationRow.__table__.c).where(
                    UsageLedgerOperationRow.id == str(operation_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return self._verified_operation(
            self._operation_contents((dict(row),))[operation_id],
            self.head,
            self.revision,
            self.entry,
            duplicate,
        )

    def operations(self, operation_ids: tuple[UUID, ...]) -> dict[UUID, StoredUsageOperation]:
        """Batch immutable dependencies; each operation keeps the same original checks."""
        if len(operation_ids) > 128 or len(set(operation_ids)) != len(operation_ids):
            raise ValueError("ledger evidence requires at most 128 unique operation IDs")
        if not operation_ids:
            return {}
        table = UsageLedgerOperationRow
        sizes = self.session.execute(
            select(
                table.id, func.length(table.canonical_request), func.length(table.canonical_result)
            ).where(table.id.in_(tuple(str(id) for id in operation_ids)))
        ).all()
        if sum(a + b for _, a, b in sizes) > 2 * 1024 * 1024:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split ledger operation evidence", 503)
        rows = self.session.execute(
            select(*table.__table__.c).where(table.id.in_(tuple(id for id, _, _ in sizes)))
        ).mappings()
        fixed = self._operation_contents(tuple(dict(row) for row in rows))
        ids: set[UUID] = set()
        revisions = set()
        for value in fixed.values():
            ids.update(value.receipt.entries)
            revisions.add((value.receipt.head.node_id, value.receipt.head.revision))
            if isinstance(value.request, UsageReversalRequest):
                ids.add(value.request.target_id)
        if len(ids) > 256:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split ledger entry dependencies", 503)
        entries = {}
        ordered = tuple(sorted(ids, key=str))
        for offset in range(0, len(ordered), 128):
            entries.update(self.entries(ordered[offset : offset + 128]))
        # Entries above already include most receipt heads. Reuse their full
        # canonical validation while keeping the separate head binding checks.
        points = {
            (value.node_id, value.revision): value
            for value in entries.values()
            if (value.node_id, value.revision) in revisions
        }
        retained_size = sum(len(canonical_ledger(value)) for value in points.values())
        if retained_size > MAX_OPERATION_HEAD_BYTES:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split ledger head dependencies", 503)
        missing_points = revisions - points.keys()
        if missing_points:
            row = UsageLedgerEntryRow
            scope = or_(
                *(and_(row.node_id == node, row.revision == rev) for node, rev in missing_points)
            )
            lengths = self.session.execute(
                select(row.id, func.length(row.canonical_entry)).where(scope)
            ).all()
            if retained_size + sum(length for _, length in lengths) > MAX_OPERATION_HEAD_BYTES:
                raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split ledger head dependencies", 503)
            points.update(
                {
                    (value.node_id, value.revision): value
                    for value in self.entries(tuple(UUID(id) for id, _ in lengths)).values()
                }
            )
        heads = {node: self.head(node) for node in {node for node, _ in revisions}}
        return {
            id: self._verified_operation(
                value,
                heads.__getitem__,
                lambda node, rev: points.get((node, rev)),
                entries.get,
                True,
            )
            for id, value in fixed.items()
        }

    def _operation_contents(
        self, rows: tuple[dict[str, Any], ...]
    ) -> dict[UUID, StoredUsageOperation]:
        retired_ids = tuple(UUID(row["id"]) for row in rows if row["canonical_request"] == "null")
        retired = LedgerOperationRetirementRepository(self.session).get_many(retired_ids)
        result = {}
        for row in rows:
            id = UUID(row["id"])
            if row["canonical_request"] == "null":
                old = retired.get(id)
                if old is None:
                    raise inconsistent()
                result[id] = old.original
            else:
                result[id] = self._operation_content(row)
        return result

    @staticmethod
    def _operation_content(row: dict[str, Any]) -> StoredUsageOperation:
        try:
            raw_request, raw_receipt = row["canonical_request"], row["canonical_result"]
            if max(len(raw_request.encode()), len(raw_receipt.encode())) > MAX_LEDGER_BYTES:
                raise ValueError("oversized operation")
            request = operation_request_adapter.validate_python(json.loads(raw_request))
            receipt = UsageLedgerReceipt.model_validate(json.loads(raw_receipt))
            fixed = StoredUsageOperation(request=request, receipt=receipt)
            if (
                str(request.id) != row["id"]
                or receipt.duplicate
                or receipt.created_at != utc(row["created_at"])
                or canonical_ledger(request) != raw_request
                or canonical_ledger(receipt) != raw_receipt
                or receipt.request_fingerprint != row["request_fingerprint"]
                or ledger_fingerprint("result", raw_receipt) != row["result_fingerprint"]
            ):
                raise ValueError("ledger operation differs from its fixed receipt")
            return fixed
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent() from None

    @staticmethod
    def _verified_operation(
        fixed: StoredUsageOperation,
        get_head: Callable[[str], UsageLedgerHead],
        get_revision: Callable[[str, int], UsageLedgerEntry | None],
        get_entry: Callable[[UUID], UsageLedgerEntry | None],
        duplicate: bool,
    ) -> StoredUsageOperation:
        try:
            request, receipt = fixed.request, fixed.receipt
            head = get_head(receipt.head.node_id)
            prefix = get_revision(receipt.head.node_id, receipt.head.revision)
            if (
                head.revision < receipt.head.revision
                or prefix is None
                or prefix.fingerprint != receipt.head.fingerprint
            ):
                raise ValueError("receipt does not name a committed ledger prefix")
            for entry_id, fingerprint in zip(
                receipt.entries, receipt.entry_fingerprints, strict=True
            ):
                entry = get_entry(entry_id)
                if (
                    entry is None
                    or (entry.fingerprint, entry.node_id) != (fingerprint, head.node_id)
                    or entry.revision > receipt.head.revision
                    or entry.recorded_at > receipt.created_at
                ):
                    raise ValueError("receipt does not bind its original entries")
                if isinstance(request, UsagePostingRequest):
                    if not isinstance(entry.details, PostedMeasurement):
                        raise ValueError("posting receipt is not a measurement")
                    measured = entry.details.measurement
                    if receipt.effect == "recorded" and (
                        measured.source_derivation_id != request.derivation_id
                        or measured.source_session_index != request.session_index
                        or measured.source_result_fingerprint != request.expected_result_fingerprint
                        or entry.details.configuration.fingerprint
                        != request.expected_configuration_fingerprint
                        or entry.actor != receipt.actor
                    ):
                        raise ValueError("recorded measurement differs from its original request")
                elif isinstance(request, UsageReversalRequest):
                    if len(receipt.entries) != 1 or not isinstance(
                        entry.details, ReversedMeasurement
                    ):
                        raise ValueError("reversal receipt is not a single explicit adjustment")
                    target = get_entry(request.target_id)
                    if (
                        target is None
                        or not isinstance(target.details, PostedMeasurement)
                        or target.fingerprint != request.expected_target_fingerprint
                        or target.revision != request.expected_target_revision
                        or entry.details.target_id != target.id
                        or entry.details.target_fingerprint != target.fingerprint
                        or entry.details.reason != request.reason
                        or entry.actor != receipt.actor
                        or entry.details.measurement
                        != MeasuredWindow.model_validate(
                            target.details.measurement.model_dump(
                                include=set(MeasuredWindow.model_fields)
                            )
                        )
                    ):
                        raise ValueError("reversal differs from its reviewed source measurement")
            return fixed.model_copy(
                update={"receipt": receipt.model_copy(update={"duplicate": duplicate})}
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent() from None

    def coverage(
        self, window: MeasuredWindow, *, at: datetime, all_owners: bool = False
    ) -> LedgerCoverage:
        reversals = aliased(UsageLedgerEntryRow)
        active = (
            select(*UsageLedgerEntryRow.__table__.c)
            .where(
                UsageLedgerEntryRow.kind == "measurement",
                UsageLedgerEntryRow.gpu_uuid == window.gpu_uuid,
                true() if all_owners else UsageLedgerEntryRow.owner_id == str(window.owner_id),
                UsageLedgerEntryRow.start_at < window.end_at,
                UsageLedgerEntryRow.end_at > window.start_at,
                ~exists(select(reversals.id).where(reversals.target_id == UsageLedgerEntryRow.id)),
            )
            .order_by(UsageLedgerEntryRow.start_at, UsageLedgerEntryRow.id)
            .limit(1025)
        )
        rows = self.session.execute(active).mappings().all()
        claims = (
            self.session.execute(
                select(*UsageLedgerClaim.__table__.c)
                .where(
                    UsageLedgerClaim.gpu_uuid == window.gpu_uuid,
                    true() if all_owners else UsageLedgerClaim.owner_id == str(window.owner_id),
                    UsageLedgerClaim.start_at < window.end_at,
                    UsageLedgerClaim.end_at > window.start_at,
                )
                .limit(1025)
            )
            .mappings()
            .all()
        )
        complete = len(rows) <= 1024 and len(claims) <= 1024
        entries = (
            list(
                self._decoded_entries(
                    tuple(dict(row) for row in rows), max_bytes=1024 * MAX_LEDGER_BYTES
                )
            )
            if complete
            else []
        )
        if complete:
            if any(entry.node_id != window.node_id for entry in entries):
                raise DomainError("USAGE_NEEDS_REVIEW", "GPU history spans conflicting nodes", 409)
            by_id = {str(entry.id): entry for entry in entries}
            if {row["entry_id"] for row in claims} != set(by_id):
                raise inconsistent()
            for claim in claims:
                measured = by_id[claim["entry_id"]].details.measurement
                if (
                    claim["entry_kind"],
                    claim["node_id"],
                    claim["gpu_uuid"],
                    claim["owner_id"],
                    utc(claim["start_at"]),
                    utc(claim["end_at"]),
                ) != (
                    "measurement",
                    measured.node_id,
                    measured.gpu_uuid,
                    str(measured.owner_id),
                    measured.start_at,
                    measured.end_at,
                ):
                    raise inconsistent()
        return LedgerCoverage(
            node_id=window.node_id,
            gpu_uuids=(window.gpu_uuid,),
            start_at=window.start_at,
            end_at=window.end_at,
            read_at=at,
            state="complete" if complete else "partial",
            records=tuple(
                ActiveUsageMeasurement(
                    id=entry.id,
                    **entry.details.measurement.model_dump(
                        include=set(MeasuredWindow.model_fields)
                    ),
                )
                for entry in entries
            ),
        )

    def append(self, entry: UsageLedgerEntry, previous: UsageLedgerHead) -> None:
        if (
            entry.node_id != previous.node_id
            or entry.revision != previous.revision + 1
            or entry.previous_fingerprint != previous.fingerprint
        ):
            raise DomainError("CONFLICT", "Ledger prefix changed before append", 409)
        if previous.revision:
            prior_at = self.require_head(previous)
            if prior_at is None or entry.recorded_at < prior_at:
                raise DomainError("CONFLICT", "Ledger clock moved before its prefix", 409)
        window = entry.details.measurement
        self.session.add(
            UsageLedgerEntryRow(
                id=str(entry.id),
                event_id=str(entry.event_id),
                node_id=entry.node_id,
                gpu_uuid=window.gpu_uuid,
                owner_id=str(window.owner_id),
                revision=entry.revision,
                kind=entry.details.kind,
                measurement_key=measurement_key(window)
                if isinstance(entry.details, PostedMeasurement)
                else None,
                target_id=str(entry.details.target_id)
                if isinstance(entry.details, ReversedMeasurement)
                else None,
                target_kind="measurement"
                if isinstance(entry.details, ReversedMeasurement)
                else None,
                start_at=window.start_at,
                end_at=window.end_at,
                observed_microseconds=window.observed_microseconds,
                recorded_at=entry.recorded_at,
                previous_fingerprint=entry.previous_fingerprint,
                fingerprint=entry.fingerprint,
                canonical_entry=canonical_ledger(entry),
            )
        )
        if previous.revision == 0:
            self.session.add(
                UsageLedgerState(
                    node_id=entry.node_id, revision=entry.revision, fingerprint=entry.fingerprint
                )
            )
        else:
            changed = self.session.execute(
                update(UsageLedgerState)
                .where(
                    UsageLedgerState.node_id == entry.node_id,
                    UsageLedgerState.revision == previous.revision,
                    UsageLedgerState.fingerprint == previous.fingerprint,
                )
                .values(revision=entry.revision, fingerprint=entry.fingerprint)
                .returning(UsageLedgerState.node_id)
            )
            if changed.scalar_one_or_none() != entry.node_id:
                raise DomainError("CONFLICT", "Ledger prefix changed before append", 409)

    def claim(self, entry: UsageLedgerEntry) -> None:
        if not isinstance(entry.details, PostedMeasurement):
            raise ValueError("only a measured entry can claim its window")
        window = entry.details.measurement
        self.session.add(
            UsageLedgerClaim(
                entry_id=str(entry.id),
                entry_kind="measurement",
                node_id=entry.node_id,
                gpu_uuid=window.gpu_uuid,
                owner_id=str(window.owner_id),
                start_at=window.start_at,
                end_at=window.end_at,
            )
        )

    def record_operation(self, request: UsageOperationRequest, receipt: UsageLedgerReceipt) -> None:
        StoredUsageOperation(request=request, receipt=receipt)
        raw_request, raw_receipt = canonical_ledger(request), canonical_ledger(receipt)
        if (
            receipt.duplicate
            or max(len(raw_request.encode()), len(raw_receipt.encode())) > MAX_LEDGER_BYTES
        ):
            raise ValueError("invalid ledger operation storage")
        self.session.add(
            UsageLedgerOperationRow(
                id=str(request.id),
                request_fingerprint=receipt.request_fingerprint,
                result_fingerprint=ledger_fingerprint("result", raw_receipt),
                canonical_request=raw_request,
                canonical_result=raw_receipt,
                created_at=receipt.created_at,
            )
        )

    def unclaim(self, entry_id: UUID, window: MeasuredWindow) -> None:
        removed = self.session.execute(
            delete(UsageLedgerClaim)
            .where(
                UsageLedgerClaim.entry_id == str(entry_id),
                UsageLedgerClaim.entry_kind == "measurement",
                UsageLedgerClaim.node_id == window.node_id,
                UsageLedgerClaim.gpu_uuid == window.gpu_uuid,
                UsageLedgerClaim.owner_id == str(window.owner_id),
                UsageLedgerClaim.start_at == window.start_at,
                UsageLedgerClaim.end_at == window.end_at,
            )
            .returning(UsageLedgerClaim.entry_id)
        )
        if removed.scalar_one_or_none() != str(entry_id):
            raise DomainError("CONFLICT", "Usage measurement projection changed", 409)
