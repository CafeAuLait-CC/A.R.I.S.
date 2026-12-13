"""Read original progress separately from unavailable old trace evidence."""

from collections.abc import Iterable
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.empty_position_models import EmptyTracePositionWorkRow
from aris.modules.lyra.models import UsageTraceRecordRow
from aris.modules.lyra.trace_capsule_schemas import TraceCapsuleHeader
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_progress_reference import (
    TraceRetirementReference,
    trace_retirement_reference,
)
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_schemas import (
    TraceRetirement,
    TraceTombstone,
    trace_tombstone,
)


class TraceRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, id: UUID) -> TraceRetirement | None:
        return self.get_many((id,)).get(id)

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, TraceRetirement]:
        values = self._decoded(ids)
        if any(isinstance(value, TraceCapsuleHeader) for value in values.values()):
            raise DomainError(
                "USAGE_EVIDENCE_EXPIRED",
                "Original trace position has expired; use the saved daily or weekly summary",
                410,
            )
        return {id: value for id, value in values.items() if isinstance(value, TraceRetirement)}

    def detail_headers(self, ids: tuple[UUID, ...]) -> dict[UUID, TraceCapsuleHeader]:
        """Only validated expired headers authorize a detail-unavailable result."""
        return {
            id: value
            for id, value in self._decoded(ids).items()
            if isinstance(value, TraceCapsuleHeader)
        }

    def references(self, ids: tuple[UUID, ...]) -> dict[UUID, TraceRetirementReference]:
        return {
            id: value.source
            if isinstance(value, TraceCapsuleHeader)
            else trace_retirement_reference(value)
            for id, value in self._decoded(ids).items()
        }

    def reference(self, id: UUID) -> TraceRetirementReference | None:
        return self.references((id,)).get(id)

    def _decoded(self, ids: tuple[UUID, ...]) -> dict[UUID, TraceRetirement | TraceCapsuleHeader]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Retired trace reads require at most 128 unique IDs")
        if not ids:
            return {}
        cap, original = TraceRetirementRow, UsageTraceRecordRow
        rows = list(
            self.db.execute(
                select(cap, *original.__table__.c)
                .join(original, original.id == cap.record_id)
                .where(cap.record_id.in_(tuple(str(id) for id in ids)))
            )
        )
        # Keep exact work rows strongly for this one bounded decode call. The
        # ORM identity map is weak; alternating work IDs must not turn a header
        # page into one SELECT per row. All original scope checks below remain.
        from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow

        capsule_works: dict[tuple[str, str], TraceCapsuleWorkRow | EmptyTracePositionWorkRow] = {}
        for scope_name, model in (
            ("retired_trace_capsule_detail", TraceCapsuleWorkRow),
            ("retired_empty_trace_position", EmptyTracePositionWorkRow),
        ):
            work_ids = {
                row[0].work_id
                for row in rows
                if row[0].canonical_receipt.startswith('{"assessment_scope":"' + scope_name + '"')
            }
            if work_ids:
                capsule_works.update(
                    {
                        (scope_name, work.work_id): work
                        for work in cast(
                            Iterable[TraceCapsuleWorkRow | EmptyTracePositionWorkRow],
                            self.db.scalars(
                                select(model)
                                .where(model.work_id.in_(tuple(work_ids)))
                                .execution_options(populate_existing=True)
                            ),
                        )
                    }
                )
        output: dict[UUID, TraceRetirement | TraceCapsuleHeader] = {}
        try:
            for row in rows:
                saved, fields = row[0], row._mapping
                if len(saved.canonical_receipt.encode()) > 270336:
                    raise ValueError("oversized retained trace progress")
                if saved.canonical_receipt.startswith(
                    (
                        '{"assessment_scope":"retired_trace_capsule_detail"',
                        '{"assessment_scope":"retired_empty_trace_position"',
                    )
                ):
                    capsule = TraceCapsuleHeader.model_validate_json(saved.canonical_receipt)
                    ref = capsule.source
                    source = ref.source
                    from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan

                    work = capsule_works.get((capsule.assessment_scope, str(ref.work_id)))
                    if work is None:
                        raise ValueError("Trace capsule retirement authority is missing")
                    scope = TraceRetentionPlan.model_validate_json(work.canonical_scope)
                    if (
                        work.scope_fingerprint != scope.fingerprint
                        or scope.trace != source.configuration
                        or work.closed_receipt_fingerprint != capsule.closed_receipt_fingerprint
                        or work.state not in {"running", "ready", "waiting", "completed", "failed"}
                    ):
                        raise ValueError("Trace capsule source authority differs")
                    if (
                        canonical_trace(capsule) != saved.canonical_receipt
                        or (
                            str(ref.retirement_id),
                            str(source.record_id),
                            str(ref.work_id),
                            ref.retirement_fingerprint,
                            ref.retired_at,
                        )
                        != (
                            saved.id,
                            saved.record_id,
                            saved.work_id,
                            saved.fingerprint,
                            utc(saved.retired_at),
                        )
                        or (
                            str(source.record_id),
                            source.configuration.consumer_id,
                            source.revision,
                            source.after_seq,
                            source.source_count,
                            source.recorded_at,
                            source.record_fingerprint,
                            saved.canonical_tombstone,
                        )
                        != tuple(
                            utc(fields[key]) if key == "created_at" else fields[key]
                            for key in (
                                "id",
                                "consumer_id",
                                "revision",
                                "after_seq",
                                "source_count",
                                "created_at",
                                "fingerprint",
                                "canonical_record",
                            )
                        )
                        or saved.canonical_tombstone
                        != canonical_trace(
                            TraceTombstone(
                                record_id=source.record_id,
                                retirement_id=ref.retirement_id,
                                provenance_fingerprint=ref.provenance_fingerprint,
                            )
                        )
                    ):
                        raise ValueError(
                            "Expired trace header differs from original source metadata"
                        )
                    output[source.record_id] = capsule
                    continue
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
