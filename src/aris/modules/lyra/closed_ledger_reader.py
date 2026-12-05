"""Public proof of removed prefixes; historical receipts do not invent old head hashes."""

from datetime import datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_models import ClosedLedgerWorkRow
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.closed_ledger_schemas import (
    ClosedLedgerBoundary,
    ClosedLedgerSourceProof,
    ClosedLedgerWeekReceipt,
)
from aris.modules.lyra.daily_aggregate_schemas import VerifiedDailyAggregateWeek
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.ledger_schemas import canonical_ledger
from aris.modules.lyra.usage_intervals import IntervalContract


class ClosedLedgerPrefixProof(IntervalContract):
    plan: DerivationRetentionPlan
    # This is the CURRENT removed prefix head, even for an older requested receipt.
    boundary: ClosedLedgerBoundary
    receipt: ClosedLedgerWeekReceipt
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def fingerprint(self) -> str:
        from aris.modules.lyra.ledger_schemas import canonical_ledger, ledger_fingerprint

        return ledger_fingerprint("closed_prefix_disposal", canonical_ledger(self))


class ClosedLedgerProgressReference(IntervalContract):
    entry_id: UUID
    operation_id: UUID
    revision: int = Field(ge=1, strict=True)


class ClosedLedgerRetentionReader:
    @staticmethod
    def _receipt(
        work: ClosedLedgerWorkRow,
    ) -> tuple[VerifiedDailyAggregateWeek, ClosedLedgerWeekReceipt]:
        if (
            len(work.canonical_proof.encode()) > 16384
            or len(work.canonical_source_proof.encode()) > 32768
        ):
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Closed proof exceeds its read budget", 503)
        try:
            proof = VerifiedDailyAggregateWeek.model_validate_json(work.canonical_proof)
            source = ClosedLedgerSourceProof.model_validate_json(work.canonical_source_proof)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Closed prefix proof is invalid", 503
            ) from None
        receipt = ClosedLedgerRepository.receipt(work, proof.week)
        if (
            proof.work_id != UUID(work.work_id)
            or work.state != "completed"
            or work.node_id != proof.plan.source.node_id
            or proof.fingerprint != work.proof_fingerprint
            or source.fingerprint != work.source_proof_fingerprint
            or source.node_id != proof.plan.source.node_id
            or source.work_id != proof.work_id
            or source.daily_proof_fingerprint != proof.fingerprint
            or receipt.fingerprint != work.receipt_fingerprint
            or canonical_ledger(proof) != work.canonical_proof
            or canonical_ledger(source) != work.canonical_source_proof
            or receipt.sealed_before
            != utc(
                datetime.combine(
                    proof.week + timedelta(days=7), time.min, ZoneInfo(proof.plan.timezone)
                )
            )
            or receipt.covered_since
            > utc(datetime.combine(proof.week, time.min, ZoneInfo(proof.plan.timezone)))
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Closed prefix receipt is inconsistent", 503
            )
        return proof, receipt

    def read_in_transaction(
        self,
        db: Session,
        plan: DerivationRetentionPlan,
        *,
        work_id: UUID | None = None,
        expected_receipt_fingerprint: str | None = None,
    ) -> ClosedLedgerPrefixProof | None:
        repository = ClosedLedgerRepository(db)
        boundary = repository.boundary(plan.source.node_id)
        if boundary is None:
            return None
        current = repository.work(boundary.work_id)
        if current is None or current.state != "completed":
            return None
        proof, receipt = self._receipt(current)
        if (
            receipt.through_revision != boundary.segment.head.revision
            or receipt.daily_proof_fingerprint != boundary.daily_proof_fingerprint
            or receipt.source_proof_fingerprint != boundary.source_proof_fingerprint
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Closed prefix head differs", 503)
        if work_id is None and proof.plan != plan:
            # Multiple configured schedules may share a node. A valid prefix for
            # another schedule is absent for this implicit discovery request.
            if (
                proof.plan.plan_id != plan.plan_id
                and work_id is None
                and expected_receipt_fingerprint is None
            ):
                return None
            raise DomainError("CONFLICT", "Requested closed prefix plan differs", 409)
        wanted = work_id or boundary.work_id
        # Only a proved ancestor of the current physical prefix may authorize old metadata.
        for _ in range(64):
            if UUID(current.work_id) == wanted:
                break
            if current.prior_work_id is None:
                raise DomainError("CONFLICT", "Requested work is outside the closed prefix", 409)
            previous = repository.work(UUID(current.prior_work_id))
            if previous is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Closed receipt ancestor is missing", 503
                )
            old_proof, old_receipt = self._receipt(previous)
            if (
                old_proof.plan.source != proof.plan.source
                or old_proof.plan.timezone != proof.plan.timezone
                or old_receipt.fingerprint != current.prior_receipt_fingerprint
                or old_proof.week + timedelta(days=7) != proof.week
                or old_receipt.sealed_before
                != utc(datetime.combine(proof.week, time.min, ZoneInfo(proof.plan.timezone)))
                or old_receipt.covered_since != receipt.covered_since
                or old_receipt.through_revision > receipt.through_revision
            ):
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Closed receipt ancestor differs", 503)
            current, proof, receipt = previous, old_proof, old_receipt
        else:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Closed receipt ancestry exceeds its budget", 503
            )
        if proof.plan != plan:
            raise DomainError("CONFLICT", "Requested closed prefix plan differs", 409)
        if (
            expected_receipt_fingerprint is not None
            and receipt.fingerprint != expected_receipt_fingerprint
        ):
            raise DomainError("CONFLICT", "Requested closed receipt fingerprint differs", 409)
        return ClosedLedgerPrefixProof(
            plan=plan, boundary=boundary, receipt=receipt, work_fingerprint=proof.work_fingerprint
        )

    def disposed_progress_in_transaction(
        self,
        db: Session,
        proof: ClosedLedgerPrefixProof,
        references: tuple[ClosedLedgerProgressReference, ...],
    ) -> frozenset[UUID]:
        """Combine original typed progress facts with the actual retired prefix/FK closure.

        The caller must obtain IDs and revision from the original Core event/audit
        pair, not manufacture absence checks as independent retirement authority.
        """
        if not 1 <= len(references) <= 64:
            raise ValueError("Progress closure reads require one to64 references")
        checked = self.read_in_transaction(
            db,
            proof.plan,
            work_id=proof.receipt.work_id,
            expected_receipt_fingerprint=proof.receipt.fingerprint,
        )
        if checked is None or checked.fingerprint != proof.fingerprint:
            raise DomainError("PROGRESS_PREFIX_CHANGED", "Closed progress source advanced", 409)
        existing_entries, existing_ops, existing_jobs = ClosedLedgerRepository(
            db
        ).retained_progress_references(
            tuple(str(r.entry_id) for r in references),
            tuple(str(r.operation_id) for r in references),
        )
        return frozenset(
            r.entry_id
            for r in references
            if r.revision <= checked.receipt.through_revision
            and str(r.entry_id) not in existing_entries
            and str(r.operation_id) not in existing_ops
            and str(r.operation_id) not in existing_jobs
        )
