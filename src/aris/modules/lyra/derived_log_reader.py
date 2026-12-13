"""Public positive closed-source facts, never invented per-entry ledger revisions."""

from uuid import UUID

from pydantic import Field
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.acceptance_retirement_models import AcceptanceRetirementWorkRow
from aris.modules.lyra.closed_ledger_reader import (
    ClosedLedgerPrefixProof,
    ClosedLedgerRetentionReader,
)
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.derived_log_repo import DerivedLogClosureRepository
from aris.modules.lyra.progress_log_gates import progress_source_gates
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementWorkRow
from aris.modules.lyra.stable_window_recording_schemas import RecordAcceptedStableWindow
from aris.modules.lyra.trace_retirement_models import TraceRetirementWorkRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository


class ClosedDerivedLogReference(IntervalContract):
    # Supplied only from original normal Core event/audit pairs by composition.
    # These facts are not independent permission to delete arbitrary objects.
    derivation_id: UUID
    source_record_id: UUID
    window_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    acceptance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class ClosedDerivedLogReader:
    def __init__(self, plans: tuple[TraceRetentionPlan, ...]) -> None:
        self.plans = {p.plan_id: p for p in plans}
        self.closed = ClosedLedgerRetentionReader()

    def proof_in_transaction(
        self, db: Session, plan: TraceRetentionPlan, work_id: UUID | None = None
    ) -> ClosedLedgerPrefixProof | None:
        base = DerivationRetentionPlan.model_validate(plan.model_dump(exclude={"trace"}))
        proof = self.closed.read_in_transaction(db, base, work_id=work_id)
        if proof is None:
            return None
        parent = RetentionWorkRepository(db).get(proof.receipt.work_id)
        if (
            parent is None
            or parent.state != "completed"
            or parent.stage != "done"
            or parent.request.fingerprint != proof.work_fingerprint
            or parent.request.definition_fingerprint != plan.definition_fingerprint
            or parent.request.source != plan.source
            or parent.detail.get("proof_day_index") != 7
        ):
            raise DomainError("CONFLICT", "Original derived-log source differs", 409)
        originals = (
            (
                db.get(
                    AcceptanceRetirementWorkRow, str(proof.receipt.work_id), populate_existing=True
                ),
                base.fingerprint,
            ),
            (
                db.get(TraceRetirementWorkRow, str(proof.receipt.work_id), populate_existing=True),
                plan.fingerprint,
            ),
            (
                db.get(
                    SegmentSetRetirementWorkRow, str(proof.receipt.work_id), populate_existing=True
                ),
                plan.fingerprint,
            ),
        )
        for row, fp in originals:
            if row is None or row.state != "completed" or row.scope_fingerprint != fp:
                return None
        return proof

    def disposed_in_transaction(
        self,
        db: Session,
        proof: ClosedLedgerPrefixProof,
        references: tuple[ClosedDerivedLogReference, ...],
    ) -> frozenset[UUID]:
        if not 1 <= len(references) <= 64 or len({r.derivation_id for r in references}) != len(
            references
        ):
            raise ValueError("Derived source closure requires one to64 unique original pairs")
        configured = self.plans.get(proof.plan.plan_id)
        if configured is None:
            return frozenset()
        requests = {
            r.derivation_id: RecordAcceptedStableWindow(
                key=r.window_key, expected_acceptance_fingerprint=r.acceptance_fingerprint
            )
            for r in references
        }
        valid = tuple(
            r for r in references if requests[r.derivation_id].derivation_id == r.derivation_id
        )
        if not valid:
            return frozenset()
        repo = DerivedLogClosureRepository(db)
        with progress_source_gates():
            repo.lock(
                proof.plan.source.node_id,
                tuple(requests[r.derivation_id].operation_id for r in valid),
                tuple(r.derivation_id for r in valid),
            )
        current = self.proof_in_transaction(db, configured, proof.receipt.work_id)
        if current is None or current.fingerprint != proof.fingerprint:
            raise DomainError("PROGRESS_PREFIX_CHANGED", "Derived source prefix advanced", 409)
        source_ids = tuple(sorted({r.source_record_id for r in valid}, key=str))
        sources = {}
        for index in range(0, len(source_ids), 16):
            sources.update(TraceRetirementRepository(db).references(source_ids[index : index + 16]))
        # The current work was just fully revalidated under the node gate.
        # Reuse that same positive proof instead of rereading its parent/source
        # successors once more for every source record in this batch.
        retired_work: dict[UUID, ClosedLedgerPrefixProof | None] = {
            current.receipt.work_id: current
        }
        for retired_source in sources.values():
            if retired_source.work_id in retired_work:
                continue
            original = RetentionWorkRepository(db).get(retired_source.work_id)
            old_plan = self.plans.get(original.request.plan_id) if original is not None else None
            old = (
                self.proof_in_transaction(db, old_plan, retired_source.work_id)
                if old_plan is not None
                else None
            )
            retired_work[retired_source.work_id] = old
        derives, ops, windows = repo.retained(
            tuple(str(r.derivation_id) for r in valid),
            tuple(str(requests[r.derivation_id].operation_id) for r in valid),
            tuple(r.window_key for r in valid),
        )
        result = set()
        for r in valid:
            source = sources.get(r.source_record_id)
            old = retired_work.get(source.work_id) if source is not None else None
            if source is None or old is None:
                continue
            config = source.source.configuration
            old_plan = self.plans[old.plan.plan_id]
            if (
                old.boundary.fingerprint != proof.boundary.fingerprint
                or old.plan.source != proof.plan.source
                or old.plan.timezone != proof.plan.timezone
                or old.receipt.sealed_before > proof.receipt.sealed_before
                or config != old_plan.trace
            ):
                continue
            # Original trace retirement and0089 header validators already prove
            # the exact immutable source week. An unavailable full position is
            # not rebuilt from empty runs or an invented source/ledger revision.
            if (
                str(r.derivation_id) not in derives
                and str(requests[r.derivation_id].operation_id) not in ops
                and r.window_key not in windows
            ):
                result.add(r.derivation_id)
        return frozenset(result)
