"""Close working proofs of a preserved accounting handoff through finite actions."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import completed_coverage_window_id
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.method_closure_schemas import AccountingHandoffClosure
from aris.modules.lyra.method_closure_service import AccountingSourceClosureService
from aris.modules.lyra.method_handoff import verified_method_predecessor
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


@dataclass(frozen=True)
class HandoffProofProgress:
    action: Literal["sealed_handoff_build", "retired_handoff_proofs", "sealed_accounting_source"]
    retired_steps: int = 0


class HandoffProofMaintenance:
    def __init__(
        self,
        builds: CompletedBuildMaintenance,
        *,
        on_closed: Callable[[Session, AccountingHandoffClosure], None] | None = None,
    ) -> None:
        self.builds, self.on_closed = builds, on_closed

    def step(
        self,
        context: BuildProofMaintenanceContext,
        configuration: ProcessingCoverageConfiguration,
        *,
        before: datetime,
        timezone: str,
    ) -> HandoffProofProgress | None:
        handoff = configuration.handoff
        if handoff is None or handoff.cutover.compute_observed_at > before:
            return None
        now = self.builds.clock()
        if now < before:
            raise DomainError("VALIDATION_ERROR", "Handoff week has not closed", 422)
        with self.builds.sessions() as db:
            transaction_budget(db, 100, 1000, 2000)
            windows = UsageWindowRepository(db)
            if windows.retention_bindings(configuration.trace.node_id, (handoff.snapshot_id,)).get(
                handoff.snapshot_id
            ) != (handoff.snapshot_fingerprint, True):
                raise DomainError("CONFLICT", "Preserved window binding is unavailable", 409)
            seal = BuildSealRepository(db).for_snapshot(handoff.snapshot_id)
            plan_id: UUID | None
            if seal is not None:
                if seal.snapshot_fingerprint != handoff.snapshot_fingerprint:
                    raise DomainError("CONFLICT", "Preserved proof seal differs", 409)
                plan_id = seal.plan_id
            else:
                plan_id, manifest_id = windows.build_references(
                    configuration.trace.node_id, handoff.snapshot_id, handoff.snapshot_fingerprint
                )
                if plan_id is None and manifest_id is not None:
                    plan_id = CoverageBuildRepository(db).manifest_plan(manifest_id)
        # A directly captured prefix has no intermediate build proofs.
        if plan_id is None or completed_coverage_window_id(plan_id) != handoff.snapshot_id:
            return self._close_source(context, configuration, before, timezone, now)
        request = SealCompletedBuild(
            plan_id=plan_id,
            expected_snapshot_fingerprint=handoff.snapshot_fingerprint,
            before=before,
            timezone=timezone,
        )
        status = self.builds.inspect(request)
        if status.state == "needs_seal":
            with self.builds.sessions() as db:
                transaction_budget(db, 100, 2000, 10000)
                saved = verified_method_predecessor(
                    db,
                    configuration,
                    UsageLedgerRepository(db).head(configuration.trace.node_id),
                    now,
                    sessions=self.builds.sessions,
                )
                if saved.request.id != completed_coverage_window_id(plan_id) or (
                    saved.consolidation is not None and saved.consolidation.build_plan_id != plan_id
                ):
                    raise DomainError("CONFLICT", "Preserved handoff build differs", 409)
            self.builds.seal(context, request)
            return HandoffProofProgress(action="sealed_handoff_build")
        if status.next_batch is not None:
            receipt = self.builds.retire(context, status.next_batch)
            return HandoffProofProgress(
                action="retired_handoff_proofs",
                retired_steps=0 if receipt.duplicate else receipt.retired_steps,
            )
        return self._close_source(context, configuration, before, timezone, now)

    def _close_source(
        self,
        context: BuildProofMaintenanceContext,
        configuration: ProcessingCoverageConfiguration,
        before: datetime,
        timezone: str,
        now: datetime,
    ) -> HandoffProofProgress | None:
        sealed = AccountingSourceClosureService(
            self.builds.sessions, on_closed=self.on_closed
        ).seal(context, configuration, before=before, timezone=timezone, now=now)
        return (
            HandoffProofProgress(action="sealed_accounting_source") if sealed is not None else None
        )
