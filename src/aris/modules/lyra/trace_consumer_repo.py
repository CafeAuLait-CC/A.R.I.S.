"""Lyra-owned candidate history; a missing cursor must never reset processing."""

import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import literal, select, text, true, update
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.models import UsageTraceCursorRow, UsageTraceRecordRow
from aris.modules.lyra.trace_consumer_schemas import (
    MAX_TRACE_RECORD_BYTES,
    StoredTraceConsumption,
    UsageTraceConfiguration,
    UsageTracePosition,
    canonical_trace,
)
from aris.modules.lyra.trace_metadata_scope import retain_trace_metadata, reused_trace_metadata
from aris.modules.lyra.trace_progress_reference import (
    TraceProgressReference,
    trace_progress_reference,
)
from aris.modules.lyra.trace_provenance import TraceProvenance
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository


def inconsistent_trace() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Stored candidate trace is inconsistent", 503)


class UsageTraceRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self, kind: str, key: str) -> None:
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            value = int.from_bytes(
                hashlib.sha256(
                    b"aris.lyra.trace.consumer.lock\x00" + kind.encode() + b"\x00" + key.encode()
                ).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SET LOCAL lock_timeout = '1000ms'"))
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": value})
        elif dialect != "sqlite":
            raise RuntimeError("unsupported candidate trace database")

    @staticmethod
    def _record(row: dict[str, Any]) -> StoredTraceConsumption:
        try:
            raw = row["canonical_record"]
            if len(raw.encode()) > MAX_TRACE_RECORD_BYTES:
                raise ValueError("candidate trace record exceeds its size budget")
            record = StoredTraceConsumption.model_validate(json.loads(raw))
            position = record.position
            if canonical_trace(record) != raw or (
                str(record.request.id),
                str(record.event_id),
                position.configuration.consumer_id,
                position.revision,
                position.after_seq,
                len(record.sources),
                record.created_at,
                record.fingerprint,
            ) != (
                row["id"],
                row["event_id"],
                row["consumer_id"],
                row["revision"],
                row["after_seq"],
                row["source_count"],
                utc(row["created_at"]),
                row["fingerprint"],
            ):
                raise ValueError("candidate trace metadata differs from its immutable record")
            return record
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_trace() from None

    def _row(self, record_id: UUID) -> dict[str, Any] | None:
        row = (
            self.session.execute(
                select(*UsageTraceRecordRow.__table__.c).where(
                    UsageTraceRecordRow.id == str(record_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row is not None else None

    @staticmethod
    def _retired(row: dict[str, Any]) -> bool:
        raw = row["canonical_record"]
        return isinstance(raw, str) and raw.startswith(
            '{"assessment_scope":"retired_trace_artifact"'
        )

    def progress(self, record_id: UUID) -> StoredTraceConsumption | TraceProvenance | None:
        reused = reused_trace_metadata(self.session, record_id)
        if reused is not None:
            return reused
        row = self._row(record_id)
        if row is None:
            return None
        if self._retired(row):
            saved = TraceRetirementRepository(self.session).get(record_id)
            if saved is None:
                raise inconsistent_trace()
            return saved.provenance
        record = self._record(row)
        retain_trace_metadata(self.session, record, row["canonical_record"])
        return record

    def source_reference_at(self, record_id: UUID) -> TraceProgressReference | None:
        row = self._row(record_id)
        if row is None:
            return None
        if self._retired(row):
            reference = TraceRetirementRepository(self.session).reference(record_id)
            if reference is None:
                raise inconsistent_trace()
            return reference.source
        return trace_progress_reference(self._record(row))

    def position_at(self, record_id: UUID) -> UsageTracePosition | None:
        progress = self.progress(record_id)
        return progress.position if progress is not None else None

    def get(self, record_id: UUID) -> StoredTraceConsumption | None:
        reused = reused_trace_metadata(self.session, record_id)
        if reused is not None:
            return reused
        row = self._row(record_id)
        if row is None:
            return None
        if self._retired(row):
            if TraceRetirementRepository(self.session).get(record_id) is None:
                raise inconsistent_trace()
            raise DomainError(
                "USAGE_EVIDENCE_EXPIRED",
                "Original trace body expired under its retention policy",
                410,
            )
        record = self._record(row)
        retain_trace_metadata(self.session, record, row["canonical_record"])
        return record

    def position(self, configuration: UsageTraceConfiguration) -> UsageTracePosition:
        # Select the latest two records independently of the pointer. The
        # one-row anchor also exposes orphan cursors and missing cursors.
        records = UsageTraceRecordRow.__table__
        cursor = UsageTraceCursorRow.__table__
        key = configuration.consumer_id
        tail = (
            select(*records.c)
            .where(records.c.consumer_id == key)
            .order_by(records.c.revision.desc())
            .limit(2)
            .subquery()
        )
        anchor = select(literal(1).label("anchor")).subquery()
        rows = (
            self.session.execute(
                select(
                    *tail.c,
                    cursor.c.record_id,
                    cursor.c.revision.label("cursor_revision"),
                    cursor.c.after_seq.label("cursor_after_seq"),
                    cursor.c.fingerprint.label("cursor_fingerprint"),
                )
                .select_from(
                    anchor.outerjoin(cursor, cursor.c.consumer_id == key).outerjoin(tail, true())
                )
                .order_by(tail.c.revision.desc())
            )
            .mappings()
            .all()
        )
        row = rows[0]
        if row["record_id"] is None and row["id"] is None:
            return UsageTracePosition(
                configuration=configuration, revision=0, after_seq=configuration.initial_after_seq
            )
        if row["record_id"] is None or row["id"] is None:
            raise inconsistent_trace()
        record = self._record(dict(row))
        position = record.position
        if position.configuration != configuration:
            raise DomainError(
                "CONFLICT", "Candidate trace configuration requires a new stream", 409
            )
        if (
            row["record_id"],
            row["cursor_revision"],
            row["cursor_after_seq"],
            row["cursor_fingerprint"],
        ) != (str(position.record_id), position.revision, position.after_seq, position.fingerprint):
            raise inconsistent_trace()
        if record.before.record_id is not None:
            if len(rows) != 2 or rows[1]["id"] != str(record.before.record_id):
                raise inconsistent_trace()
            previous = dict(rows[1])
            parent = (
                self.get(record.before.record_id)
                if self._retired(previous)
                else self._record(previous)
            )
            if parent is None or parent.position != record.before:
                raise inconsistent_trace()
        return position

    def source_records(
        self,
        consumer_id: str,
        *,
        through_revision: int,
        first_seq: int,
        last_seq: int,
        after_revision: int,
    ) -> tuple[StoredTraceConsumption, ...]:
        rows = (
            self.session.execute(
                select(*UsageTraceRecordRow.__table__.c)
                .where(
                    UsageTraceRecordRow.consumer_id == consumer_id,
                    UsageTraceRecordRow.revision > after_revision,
                    UsageTraceRecordRow.revision <= through_revision,
                    UsageTraceRecordRow.after_seq >= first_seq,
                    UsageTraceRecordRow.after_seq - UsageTraceRecordRow.source_count < last_seq,
                )
                .order_by(UsageTraceRecordRow.revision)
                .limit(8)
            )
            .mappings()
            .all()
        )
        result = []
        for row in rows:
            if self._retired(dict(row)):
                # Validate the retained provenance before reporting normal expiry.
                self.get(UUID(row["id"]))
                raise inconsistent_trace()
            result.append(self._record(dict(row)))
        return tuple(result)

    def append(self, record: StoredTraceConsumption) -> None:
        before, after = record.before, record.position
        self.session.add(
            UsageTraceRecordRow(
                id=str(record.request.id),
                event_id=str(record.event_id),
                consumer_id=before.configuration.consumer_id,
                revision=after.revision,
                after_seq=after.after_seq,
                source_count=len(record.sources),
                created_at=record.created_at,
                fingerprint=record.fingerprint,
                canonical_record=canonical_trace(record),
            )
        )
        self.session.flush()
        if before.revision == 0:
            self.session.add(
                UsageTraceCursorRow(
                    consumer_id=before.configuration.consumer_id,
                    record_id=str(record.request.id),
                    revision=after.revision,
                    after_seq=after.after_seq,
                    fingerprint=record.fingerprint,
                )
            )
        else:
            changed = self.session.execute(
                update(UsageTraceCursorRow)
                .where(
                    UsageTraceCursorRow.consumer_id == before.configuration.consumer_id,
                    UsageTraceCursorRow.record_id == str(before.record_id),
                    UsageTraceCursorRow.revision == before.revision,
                    UsageTraceCursorRow.after_seq == before.after_seq,
                    UsageTraceCursorRow.fingerprint == before.fingerprint,
                )
                .values(
                    record_id=str(record.request.id),
                    revision=after.revision,
                    after_seq=after.after_seq,
                    fingerprint=record.fingerprint,
                )
                .returning(UsageTraceCursorRow.consumer_id)
            ).scalar_one_or_none()
            if changed != before.configuration.consumer_id:
                raise DomainError("CONFLICT", "Candidate trace cursor changed before append", 409)
