"""Validate expired analysis metadata without reintroducing its removed evidence."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.models import (
    UsageResidencySegmentRow,
    UsageResidencySegmentSetRow,
    UsageTraceAttestationRow,
)
from aris.modules.lyra.segment_provenance import SegmentIndexHeader, segment_index_fingerprint
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementRow
from aris.modules.lyra.segment_retirement_schemas import SegmentSetRetirement, segment_tombstone
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository


def inconsistent_retired_segments() -> DomainError:
    return DomainError(
        "DEPENDENCY_UNAVAILABLE", "Retired residency segment metadata is inconsistent", 503
    )


class SegmentSetRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, id: UUID) -> SegmentSetRetirement | None:
        return self.get_many((id,)).get(id)

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, SegmentSetRetirement]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Retired segment reads require at most 128 unique IDs")
        if not ids:
            return {}
        cap, original, proof, source = (
            SegmentSetRetirementRow,
            UsageResidencySegmentSetRow,
            UsageTraceAttestationRow,
            TraceRetirementRow,
        )
        rows = self.db.execute(
            select(
                cap,
                *original.__table__.c,
                proof.record_id.label("source_record_id"),
                proof.fingerprint.label("attestation_fingerprint"),
                proof.revision.label("source_revision"),
                proof.first_seq.label("source_first_seq"),
                proof.last_seq.label("source_last_seq"),
                source.record_id.label("retired_source_id"),
            )
            .join(original, original.id == cap.set_id)
            .join(proof, proof.id == original.attestation_id)
            .join(source, source.id == cap.trace_retirement_id)
            .where(cap.set_id.in_(tuple(str(id) for id in ids)))
        ).all()
        parents = TraceRetirementRepository(self.db).references(
            tuple(UUID(row._mapping["retired_source_id"]) for row in rows)
        )
        result = {}
        try:
            for row in rows:
                saved, fields = row[0], row._mapping
                if len(saved.canonical_receipt.encode()) > 8192:
                    raise ValueError("Retired segment header exceeds its budget")
                value = SegmentSetRetirement.model_validate_json(saved.canonical_receipt)
                header = value.provenance
                parent = parents.get(UUID(fields["retired_source_id"]))
                if parent is None:
                    raise ValueError("Original trace retirement is unavailable")
                value.require_source(parent)
                if (
                    canonical_trace(value) != saved.canonical_receipt
                    or segment_tombstone(value) != saved.canonical_tombstone
                    or (str(value.id), str(value.work_id), value.fingerprint, value.retired_at)
                    != (saved.id, saved.work_id, saved.fingerprint, utc(saved.retired_at))
                    or (
                        str(header.request.id),
                        str(header.event_id),
                        str(header.request.source.attestation_id),
                        header.consumer_id,
                        header.segment_count,
                        header.created_at,
                        header.original_fingerprint,
                        saved.canonical_tombstone,
                        str(header.source_record_id),
                        header.request.source.expected_attestation_fingerprint,
                        header.source_revision,
                        header.source_first_seq,
                        header.source_last_seq,
                    )
                    != tuple(
                        utc(fields[key]) if key == "created_at" else fields[key]
                        for key in (
                            "id",
                            "event_id",
                            "attestation_id",
                            "consumer_id",
                            "segment_count",
                            "created_at",
                            "fingerprint",
                            "canonical_record",
                            "source_record_id",
                            "attestation_fingerprint",
                            "source_revision",
                            "source_first_seq",
                            "source_last_seq",
                        )
                    )
                ):
                    raise ValueError("Retired segments differ from immutable original metadata")
                index = tuple(
                    SegmentIndexHeader.model_validate(dict(fields))
                    for fields in self.db.execute(
                        select(*UsageResidencySegmentRow.__table__.c)
                        .where(UsageResidencySegmentRow.set_id == str(header.request.id))
                        .order_by(UsageResidencySegmentRow.segment_index)
                        .limit(16385)
                    ).mappings()
                )
                if len(index) != header.segment_count or (
                    segment_index_fingerprint(index) != header.index_fingerprint
                ):
                    raise ValueError("Retained original segment index differs")
                result[header.request.id] = value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_retired_segments() from None
        return result

    def append_many(self, values: tuple[SegmentSetRetirement, ...]) -> None:
        ids = tuple(value.provenance.request.id for value in values)
        if not 1 <= len(values) <= 16 or len(set(ids)) != len(ids):
            raise ValueError("Segment retirement writes require at most 16 unique IDs")
        self.db.add_all(
            SegmentSetRetirementRow(
                set_id=str(value.provenance.request.id),
                trace_retirement_id=str(value.trace_retirement_id),
                id=str(value.id),
                work_id=str(value.work_id),
                fingerprint=value.fingerprint,
                canonical_receipt=canonical_trace(value),
                canonical_tombstone=segment_tombstone(value),
                retired_at=value.retired_at,
            )
            for value in values
        )
        self.db.flush()
        if self.get_many(ids) != {value.provenance.request.id: value for value in values}:
            raise inconsistent_retired_segments()
