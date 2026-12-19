"""Lyra-owned segment SQL; reads original immutable entries, never mutable claims."""

from collections.abc import Iterator
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, Select, and_, cast, exists, func, select
from sqlalchemy.orm import Session, aliased

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.closed_ledger_schemas import expired_ledger_detail
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerEntry, canonical_ledger
from aris.modules.lyra.ledger_segment_decode import (
    decode_segment_row,
    reused_segment,
    snapshot_segment_query,
)
from aris.modules.lyra.ledger_segment_schemas import (
    MAX_LEDGER_SEGMENT_BYTES,
    MAX_LEDGER_SEGMENT_SOURCE_BYTES,
    LedgerSegmentReference,
    StoredLedgerSegment,
)
from aris.modules.lyra.models import LedgerSegmentRow, UsageLedgerEntryRow


def segment_inconsistent() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Stored ledger segment is inconsistent", 503)


class LedgerSegmentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, id: UUID) -> StoredLedgerSegment | None:
        cached = reused_segment(self.session, id)
        if cached is not None:
            return cached
        return self._one(
            select(*LedgerSegmentRow.__table__.c).where(LedgerSegmentRow.id == str(id))
        )

    def _one(self, query: Select[Any], reuse_by_id: bool = False) -> StoredLedgerSegment | None:
        # Only an explicit read-only snapshot can already own a validated
        # body under a different query key. Otherwise fetch the row atomically.
        if reuse_by_id:
            id = self.session.scalar(query.with_only_columns(LedgerSegmentRow.id))
            return self.get(UUID(id)) if id is not None else None
        row = self.session.execute(query).mappings().one_or_none()
        if row is None:
            return None
        if row["canonical_segment"].startswith('{"assessment_scope":"closed_ledger_segment",'):
            if ClosedLedgerRepository(self.session).for_segment(UUID(row["id"])) is None:
                raise segment_inconsistent()
            raise expired_ledger_detail()
        return decode_segment_row(self.session, dict(row), self._stored)

    def reference(self, id: UUID) -> LedgerSegmentReference | None:
        boundary = ClosedLedgerRepository(self.session).for_segment(id)
        if boundary is not None:
            return boundary.segment
        value = self.get(id)
        return value.reference() if value is not None else None

    def latest_reference(self, node_id: str) -> LedgerSegmentReference | None:
        value = self.latest(node_id)
        if value is not None:
            return value.reference()
        boundary = ClosedLedgerRepository(self.session).boundary(node_id)
        return boundary.segment if boundary is not None else None

    @staticmethod
    def _stored(row: dict[str, Any]) -> StoredLedgerSegment:
        try:
            raw = row["canonical_segment"]
            if len(raw.encode()) > MAX_LEDGER_SEGMENT_BYTES:
                raise ValueError("oversized ledger segment")
            value = StoredLedgerSegment.model_validate_json(raw)
            if canonical_ledger(value) != raw or (
                str(value.request.id),
                str(value.event_id),
                str(value.request.previous.id) if value.request.previous else None,
                value.configuration.node_id,
                value.configuration.fingerprint,
                value.entries[0].revision,
                value.entries[-1].revision,
                str(value.entries[-1].entry_id),
                min(x.start_at for x in value.entries),
                max(x.end_at for x in value.entries),
                value.fingerprint,
                value.created_at,
            ) != (
                row["id"],
                row["event_id"],
                row["previous_id"],
                row["node_id"],
                row["configuration_fingerprint"],
                row["first_revision"],
                row["last_revision"],
                row["tail_entry_id"],
                utc(row["minimum_start"]),
                utc(row["maximum_end"]),
                row["fingerprint"],
                utc(row["created_at"]),
            ):
                raise ValueError("ledger segment metadata differs from its canonical record")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise segment_inconsistent() from None

    def latest(self, node_id: str) -> StoredLedgerSegment | None:
        return snapshot_segment_query(
            self.session,
            ("latest", node_id, 0),
            lambda reuse: self._one(
                select(*LedgerSegmentRow.__table__.c)
                .where(
                    LedgerSegmentRow.node_id == node_id, LedgerSegmentRow.tail_entry_id.is_not(None)
                )
                .order_by(LedgerSegmentRow.last_revision.desc())
                .limit(1),
                reuse,
            ),
        )

    def latest_position(self, node_id: str) -> tuple[UUID, int, str] | None:
        """Scheduling metadata only; capture/read authority still verifies the canonical segment."""
        row = self.session.execute(
            select(
                LedgerSegmentRow.id,
                LedgerSegmentRow.last_revision,
                LedgerSegmentRow.configuration_fingerprint,
            )
            .where(LedgerSegmentRow.node_id == node_id)
            .order_by(LedgerSegmentRow.last_revision.desc())
            .limit(1)
        ).one_or_none()
        return (UUID(row[0]), row[1], row[2]) if row is not None else None

    def append(self, value: StoredLedgerSegment) -> None:
        self.session.add(
            LedgerSegmentRow(
                id=str(value.request.id),
                event_id=str(value.event_id),
                previous_id=str(value.request.previous.id) if value.request.previous else None,
                node_id=value.configuration.node_id,
                configuration_fingerprint=value.configuration.fingerprint,
                first_revision=value.entries[0].revision,
                last_revision=value.entries[-1].revision,
                tail_entry_id=str(value.entries[-1].entry_id),
                minimum_start=min(x.start_at for x in value.entries),
                maximum_end=max(x.end_at for x in value.entries),
                fingerprint=value.fingerprint,
                canonical_segment=canonical_ledger(value),
                created_at=value.created_at,
            )
        )

    def _bounded_page(
        self,
        model: type[LedgerSegmentRow] | type[UsageLedgerEntryRow],
        scope: tuple[Any, ...],
        column: Any,
        order: Any,
        *,
        max_rows: int,
        max_bytes: int,
        limit: int,
    ) -> tuple[int, int, list[dict[str, Any]]]:
        """Read counts and the first bounded page from a single statement snapshot."""
        size = (
            func.octet_length(column)
            if self.session.get_bind().dialect.name == "postgresql"
            else func.length(cast(column, LargeBinary))
        )
        budget = (
            select(func.count().label("_rows"), func.coalesce(func.sum(size), 0).label("_bytes"))
            .where(*scope)
            .subquery()
        )
        # Preserve a single count-only row for an empty or oversized scope.
        statement = (
            select(budget.c._rows, budget.c._bytes, *model.__table__.c)
            .select_from(budget)
            .outerjoin(
                model,
                and_(*scope, budget.c._rows <= max_rows, budget.c._bytes <= max_bytes),
            )
            .order_by(order)
            .limit(limit)
        )
        page = self.session.execute(statement).mappings().all()
        count, encoded = int(page[0]["_rows"]), int(page[0]["_bytes"])
        rows = [
            {k: v for k, v in row.items() if k not in ("_rows", "_bytes")}
            for row in page
            if row["id"] is not None
        ]
        return count, encoded, rows

    def entries(
        self, node_id: str, first: int, last: int
    ) -> tuple[tuple[UsageLedgerEntry, ...], int]:
        if not 0 < last - first + 1 <= 256:
            raise DomainError(
                "VALIDATION_ERROR", "Ledger segment range exceeds its entry budget", 422
            )
        scope = (
            UsageLedgerEntryRow.node_id == node_id,
            UsageLedgerEntryRow.revision.between(first, last),
        )
        count, size, rows = self._bounded_page(
            UsageLedgerEntryRow,
            scope,
            UsageLedgerEntryRow.canonical_entry,
            UsageLedgerEntryRow.revision,
            max_rows=last - first + 1,
            max_bytes=MAX_LEDGER_SEGMENT_SOURCE_BYTES,
            limit=257,
        )
        if count != last - first + 1:
            raise segment_inconsistent()
        if size > MAX_LEDGER_SEGMENT_SOURCE_BYTES:
            raise DomainError("LEDGER_SEGMENT_TOO_LARGE", "Split the original ledger segment", 503)
        if len(rows) != count:
            raise segment_inconsistent()
        values = UsageLedgerRepository(self.session)._decoded_entries(
            tuple(rows), max_bytes=MAX_LEDGER_SEGMENT_SOURCE_BYTES
        )
        return values, sum(len(canonical_ledger(value).encode()) for value in values)

    def targets(self, ids: tuple[UUID, ...], remaining_bytes: int) -> tuple[UsageLedgerEntry, ...]:
        if not ids:
            return ()
        if len(ids) > 256:
            raise segment_inconsistent()
        scope = (UsageLedgerEntryRow.id.in_(tuple(str(id) for id in ids)),)
        count, size, rows = self._bounded_page(
            UsageLedgerEntryRow,
            scope,
            UsageLedgerEntryRow.canonical_entry,
            UsageLedgerEntryRow.revision,
            max_rows=len(ids),
            max_bytes=remaining_bytes,
            limit=257,
        )
        if count != len(ids):
            raise segment_inconsistent()
        if size > remaining_bytes:
            raise DomainError(
                "LEDGER_SEGMENT_TOO_LARGE", "Split ledger segment target dependencies", 503
            )
        if len(rows) != count:
            raise segment_inconsistent()
        return UsageLedgerRepository(self.session)._decoded_entries(
            tuple(rows), max_bytes=remaining_bytes
        )

    def has_historical_overlap(self, node_id: str, first: int, last: int) -> bool:
        incoming, old, reversal = (aliased(UsageLedgerEntryRow) for _ in range(3))
        already_reversed = exists(
            select(reversal.id).where(
                reversal.node_id == old.node_id,
                reversal.kind == "reversal",
                reversal.target_id == old.id,
                reversal.revision < incoming.revision,
            )
        ).correlate(incoming, old)
        # One indexed witness per incoming measurement avoids a join plan that
        # repeatedly scans lifetime history when recent revision estimates lag.
        witness = (
            select(old.id)
            .where(
                old.node_id == incoming.node_id,
                old.kind == "measurement",
                old.gpu_uuid == incoming.gpu_uuid,
                old.owner_id == incoming.owner_id,
                # This implied constant bound also lets the planner exclude
                # later history when reverifying an old fixed batch.
                old.revision < last,
                old.revision < incoming.revision,
                old.start_at < incoming.end_at,
                old.end_at > incoming.start_at,
                ~already_reversed,
            )
            .correlate(incoming)
            .limit(1)
            .scalar_subquery()
        )
        query = (
            select(incoming.id)
            .where(
                incoming.node_id == node_id,
                incoming.kind == "measurement",
                incoming.revision.between(first, last),
                witness.is_not(None),
            )
            .limit(1)
        )
        return self.session.scalar(query) is not None

    def covering(self, node_id: str, revision: int) -> StoredLedgerSegment | None:
        return snapshot_segment_query(
            self.session,
            ("covering", node_id, revision),
            lambda reuse: self._one(
                select(*LedgerSegmentRow.__table__.c)
                .where(
                    LedgerSegmentRow.node_id == node_id,
                    LedgerSegmentRow.tail_entry_id.is_not(None),
                    LedgerSegmentRow.first_revision <= revision,
                    LedgerSegmentRow.last_revision >= revision,
                )
                .order_by(LedgerSegmentRow.last_revision)
                .limit(1),
                reuse,
            ),
        )

    def covering_many(
        self, node_id: str, revisions: tuple[int, ...], *, max_bytes: int
    ) -> tuple[StoredLedgerSegment, ...]:
        """At most 128 point lookups, without loading intervening lifetime history."""
        if not revisions:
            return ()
        if len(revisions) > 128 or any(type(value) is not int or value < 1 for value in revisions):
            raise DomainError("VALIDATION_ERROR", "Invalid ledger head dependency page", 422)
        lookups = tuple(
            select(LedgerSegmentRow.id)
            .where(
                LedgerSegmentRow.node_id == node_id,
                LedgerSegmentRow.tail_entry_id.is_not(None),
                LedgerSegmentRow.first_revision <= revision,
                LedgerSegmentRow.last_revision >= revision,
            )
            .order_by(LedgerSegmentRow.last_revision)
            .limit(1)
            .correlate(None)
            .scalar_subquery()
            for revision in sorted(set(revisions))
        )
        scope = LedgerSegmentRow.id.in_(lookups)
        column = LedgerSegmentRow.canonical_segment
        encoded = (
            func.octet_length(column)
            if self.session.get_bind().dialect.name == "postgresql"
            else func.length(cast(column, LargeBinary))
        )
        count, size = self.session.execute(
            select(func.count(), func.coalesce(func.sum(encoded), 0)).where(scope)
        ).one()
        if int(count) > len(revisions) or int(size) > max_bytes:
            raise DomainError("USAGE_REPORT_TOO_LARGE", "Split ledger head dependencies", 503)
        if not int(count):
            return ()
        rows = (
            self.session.execute(
                select(*LedgerSegmentRow.__table__.c)
                .where(scope)
                .order_by(LedgerSegmentRow.first_revision)
                .limit(129)
            )
            .mappings()
            .all()
        )
        if len(rows) != int(count):
            raise DomainError(
                "RETRYABLE_DATABASE_ERROR", "Ledger index advanced during dependency read", 503
            )
        return tuple(decode_segment_row(self.session, dict(row), self._stored) for row in rows)

    def intersecting(
        self,
        node_id: str,
        through_revision: int,
        start_at: datetime,
        end_at: datetime,
        *,
        configuration_fingerprint: str,
        max_segments: int,
        max_bytes: int,
    ) -> Iterator[StoredLedgerSegment]:
        scope = (
            LedgerSegmentRow.node_id == node_id,
            LedgerSegmentRow.tail_entry_id.is_not(None),
            LedgerSegmentRow.configuration_fingerprint == configuration_fingerprint,
            LedgerSegmentRow.first_revision <= through_revision,
            LedgerSegmentRow.minimum_start < end_at,
            LedgerSegmentRow.maximum_end > start_at,
        )
        page_size = 16
        count, size, page = self._bounded_page(
            LedgerSegmentRow,
            scope,
            LedgerSegmentRow.canonical_segment,
            LedgerSegmentRow.first_revision,
            max_rows=max_segments,
            max_bytes=max_bytes,
            limit=page_size,
        )
        if count > max_segments or size > max_bytes:
            raise DomainError("USAGE_REPORT_TOO_LARGE", "Split the indexed ledger window", 503)
        seen = 0
        while page:
            for row in page:
                seen += 1
                if seen > count:
                    raise segment_inconsistent()
                yield decode_segment_row(self.session, row, self._stored)
            if len(page) < page_size:
                break
            rows = self.session.execute(
                select(*LedgerSegmentRow.__table__.c)
                .where(*scope, LedgerSegmentRow.first_revision > page[-1]["first_revision"])
                .order_by(LedgerSegmentRow.first_revision)
                .limit(page_size)
            ).mappings()
            page = [dict(record) for record in rows]
        if seen != count:
            raise segment_inconsistent()
