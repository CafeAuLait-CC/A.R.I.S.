"""Positive preparation-row exits; original producer fingerprints remain Core facts."""

import json
from datetime import date, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerPrefixProof
from aris.modules.lyra.derived_log_reader import ClosedDerivedLogReader
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.pipeline_retirement_repo import PipelineRetirementRepository
from aris.modules.lyra.progress_log_gates import progress_source_gates
from aris.modules.lyra.recording_pipeline_schemas import recording_pipeline_child_id
from aris.modules.lyra.segment_provenance import SegmentSetProvenance
from aris.modules.lyra.segment_retirement_repo import SegmentSetRetirementRepository
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from aris.modules.lyra.trace_capsule_schemas import TraceCapsuleHeader
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository


class PreparedLogSnapshot(IntervalContract):
    plan: TraceRetentionPlan
    proof: ClosedLedgerPrefixProof
    original_count: int
    original_bytes: int
    retired_count: int
    removed_bytes: int

    @property
    def fingerprint(self) -> str:
        # Stable original exit evidence, not the later advancing physical head.
        # Full current proof equality is still required inside every write.
        values = {
            "plan_fingerprint": self.plan.fingerprint,
            "work_fingerprint": self.proof.work_fingerprint,
            "receipt_fingerprint": self.proof.receipt.fingerprint,
            "original_count": self.original_count,
            "original_bytes": self.original_bytes,
            "retired_count": self.retired_count,
            "removed_bytes": self.removed_bytes,
        }
        return trace_fingerprint(
            "prepared_log_source_exit", json.dumps(values, sort_keys=True, separators=(",", ":"))
        )


class PreparedLogSource(IntervalContract):
    header: TraceCapsuleHeader
    segment: SegmentSetProvenance


class ClosedPreparedLogReader(ClosedDerivedLogReader):
    def work_page(
        self, db: Session, after: tuple[date, UUID] | None = None
    ) -> tuple[tuple[date, UUID], ...]:
        return PipelineRetirementRepository(db).log_work_page(
            tuple(str(p) for p in self.plans), after
        )

    def discovery_epoch(self, db: Session, *, now: datetime) -> str:
        hint = PipelineRetirementRepository(db).log_discovery_epoch(
            tuple(str(p) for p in self.plans), now
        )
        return trace_fingerprint("prepared_discovery_hint", json.dumps(hint, separators=(",", ":")))

    def snapshot_in_transaction(
        self, db: Session, work_id: UUID, *, now: datetime
    ) -> PreparedLogSnapshot | None:
        parent = RetentionWorkRepository(db).get(work_id)
        plan = self.plans.get(parent.request.plan_id) if parent else None
        if plan is None:
            return None
        repo = PipelineRetirementRepository(db)
        row = repo.work(work_id)
        if (
            row is None
            or row.state not in {"waiting", "completed"}
            or (
                row.state == "waiting"
                and (
                    row.reason != "WAITING_TRACE_CAPSULE_DETAIL"
                    or row.available_at is None
                    or utc(row.available_at) <= utc(now)
                )
            )
        ):
            return None
        proof = self.proof_in_transaction(db, plan, work_id)
        cap = TraceCapsuleRepository(db).work(work_id)
        if proof is None:
            return None
        if (
            cap is None
            or cap.canonical_scope != canonical_trace(plan)
            or cap.scope_fingerprint != plan.fingerprint
            or cap.closed_receipt_fingerprint != proof.receipt.fingerprint
            or row.canonical_scope != canonical_trace(plan)
            or row.scope_fingerprint != plan.fingerprint
            or row.source_work_fingerprint != proof.work_fingerprint
            or row.closed_receipt_fingerprint != proof.receipt.fingerprint
            or row.transient_guard is not None
        ):
            raise DomainError("CONFLICT", "Original pipeline row exit authority differs", 409)
        count, size = repo.totals(work_id)
        if (
            row.retired_count != row.original_count - count
            or row.removed_bytes != row.original_bytes - size
        ):
            raise DomainError("CONFLICT", "Original pipeline row exit counters differ", 409)
        if row.retired_count < 1 or utc(now) < plan.eligible_at(proof.receipt.week):
            return None
        return PreparedLogSnapshot(
            plan=plan,
            proof=proof,
            original_count=row.original_count,
            original_bytes=row.original_bytes,
            retired_count=row.retired_count,
            removed_bytes=row.removed_bytes,
        )

    def source_ids(self, db: Session, snapshot: PreparedLogSnapshot) -> tuple[UUID, ...]:
        return PipelineRetirementRepository(db).log_source_ids(snapshot.proof.receipt.work_id)

    def source_page(
        self, db: Session, snapshot: PreparedLogSnapshot, after: UUID | None
    ) -> tuple[UUID, ...]:
        return PipelineRetirementRepository(db).log_source_page(
            snapshot.proof.receipt.work_id, after
        )

    def disposed_preparations_in_transaction(
        self, db: Session, snapshot: PreparedLogSnapshot, ids: tuple[UUID, ...], *, now: datetime
    ) -> dict[UUID, PreparedLogSource]:
        if not 1 <= len(ids) <= 32 or len(set(ids)) != len(ids):
            raise ValueError("Prepared closure requires one to32 original sources")
        with progress_source_gates():
            UsageTraceRepository(db).lock("consumer", snapshot.plan.trace.consumer_id)
            UsageLedgerRepository(db).lock("node", snapshot.plan.source.node_id, timeout_ms=None)
        current = self.snapshot_in_transaction(db, snapshot.proof.receipt.work_id, now=now)
        if current != snapshot:
            raise DomainError("PROGRESS_PREFIX_CHANGED", "Pipeline row exit source advanced", 409)
        headers = TraceRetirementRepository(db).detail_headers(ids)
        present = PipelineRetirementRepository(db).log_present(ids)
        segments = SegmentSetRetirementRepository(db).get_many(
            tuple(recording_pipeline_child_id(id, "segments") for id in ids)
        )
        result = {}
        for id, header in headers.items():
            value = segments.get(recording_pipeline_child_id(id, "segments"))
            if id in present or value is None:
                continue
            value.require_source(header.source)
            segment = value.provenance
            if (
                header.source.work_id == snapshot.proof.receipt.work_id
                and header.closed_receipt_fingerprint == snapshot.proof.receipt.fingerprint
                and header.source.source.configuration == snapshot.plan.trace
                and segment.request.source.attestation_id
                == recording_pipeline_child_id(id, "attestation")
            ):
                result[id] = PreparedLogSource(header=header, segment=segment)
        return result
