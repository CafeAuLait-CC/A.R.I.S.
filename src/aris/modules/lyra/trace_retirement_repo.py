"""Read original progress separately from unavailable old trace evidence."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.models import UsageTraceRecordRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_schemas import TraceRetirement, trace_tombstone


class TraceRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, id: UUID) -> TraceRetirement | None:
        return self.get_many((id,)).get(id)

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, TraceRetirement]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Retired trace reads require at most 128 unique IDs")
        if not ids:
            return {}
        cap, original = TraceRetirementRow, UsageTraceRecordRow
        rows = self.db.execute(
            select(cap, *original.__table__.c)
            .join(original, original.id == cap.record_id)
            .where(cap.record_id.in_(tuple(str(id) for id in ids)))
        )
        output = {}
        try:
            for row in rows:
                saved, fields = row[0], row._mapping
                if len(saved.canonical_receipt.encode()) > 270336:
                    raise ValueError("oversized retained trace progress")
                value = TraceRetirement.model_validate_json(saved.canonical_receipt)
                p, r = value.provenance, value.provenance.receipt
                if (
                    canonical_trace(value) != saved.canonical_receipt
                    or trace_tombstone(value) != saved.canonical_tombstone
                    or (
                        str(value.id),
                        str(r.id),
                        str(value.work_id),
                        value.fingerprint,
                        value.retired_at,
                    )
                    != (
                        saved.id,
                        saved.record_id,
                        saved.work_id,
                        saved.fingerprint,
                        utc(saved.retired_at),
                    )
                    or (
                        str(r.id),
                        str(r.event_id),
                        p.position.configuration.consumer_id,
                        p.position.revision,
                        p.position.after_seq,
                        r.source_count,
                        p.position.recorded_at,
                        p.position.fingerprint,
                        saved.canonical_tombstone,
                    )
                    != tuple(
                        utc(fields[key]) if key == "created_at" else fields[key]
                        for key in (
                            "id",
                            "event_id",
                            "consumer_id",
                            "revision",
                            "after_seq",
                            "source_count",
                            "created_at",
                            "fingerprint",
                            "canonical_record",
                        )
                    )
                ):
                    raise ValueError("retained progress differs from immutable original metadata")
                output[r.id] = value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Retired trace progress is inconsistent", 503
            ) from None
        return output

    def append_many(self, values: tuple[TraceRetirement, ...]) -> None:
        ids = tuple(v.provenance.receipt.id for v in values)
        if not 1 <= len(values) <= 16 or len(set(ids)) != len(ids):
            raise ValueError("Trace retirement writes require at most 16 unique IDs")
        self.db.add_all(
            [
                TraceRetirementRow(
                    record_id=str(v.provenance.receipt.id),
                    id=str(v.id),
                    work_id=str(v.work_id),
                    fingerprint=v.fingerprint,
                    canonical_receipt=canonical_trace(v),
                    canonical_tombstone=trace_tombstone(v),
                    retired_at=v.retired_at,
                )
                for v in values
            ]
        )
        self.db.flush()
        if self.get_many(ids) != {v.provenance.receipt.id: v for v in values}:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Retired trace progress was not saved", 503)
