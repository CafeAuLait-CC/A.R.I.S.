"""One resumable correction stage, using the existing day builder and verifier."""

from pydantic import JsonValue
from sqlalchemy.exc import SQLAlchemyError

from aris.apps.composition.daily_coverage import prepare_day_revision, verify_day_revision
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.weekly_from_daily import WeeklyFromDaily
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import revision_coverage_target
from aris.modules.nova.report_correction_schemas import ReportCorrectionWork
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService


class ReportCorrectionCoordinator:
    def __init__(
        self,
        work: ReportCorrectionWorkService,
        *,
        prefix_proofs_per_tick: int = 1,
        transaction_timeout_ms: int = 12000,
    ) -> None:
        if not 1 <= prefix_proofs_per_tick <= 8 or not 1000 <= transaction_timeout_ms <= 30000:
            raise ValueError(
                "Report correction steps require finite source and transaction budgets"
            )
        work.require_writer()
        self.work, self.clock = work, work.sources.clock
        self.proofs, self.timeout_ms = prefix_proofs_per_tick, transaction_timeout_ms
        self.schedules = CoverageScheduleService(work.sessions, enabled=True, clock=self.clock)
        self.maintenance = CompletedBuildMaintenance(work.sessions, clock=self.clock)

    def run_once(self) -> dict[str, JsonValue]:
        claimed = self.work.claim()
        if claimed is None:
            return {"state": "idle", "made_progress": False}
        try:
            value = self._advance(claimed)
        except (DomainError, SQLAlchemyError) as error:
            failure = (
                error
                if isinstance(error, DomainError)
                else DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Report preparation database is unavailable", 503
                )
            )
            value = self.work.fail(claimed, failure)
        return {
            **self.work.receipt(value, reused=False),
            "stage": value.stage,
            "made_progress": value.state == "pending" and value.reason is None,
            "error_code": value.reason,
        }

    def _advance(self, claimed: ReportCorrectionWork) -> ReportCorrectionWork:
        request, sources = claimed.request, self.work.sources
        actor = ActorContext(actor_id=request.prepared_by, request_id="report-correction-worker")
        with self.work.sessions() as db:
            transaction_budget(db, 100, 1000, 3000)
            self.work.inspect_in_transaction(db, actor, request.id)
            definition, original = sources.original(db, actor, request.plan_id, request.original)
        if claimed.stage == "prepare":
            result = prepare_day_revision(
                self.schedules,
                definition,
                request.day,
                request.revision_id,
                prefix_proofs_per_tick=self.proofs,
                transaction_timeout_ms=self.timeout_ms,
            )
            candidate = result.get("candidate")
            if result.get("state") == "revision_ready" and isinstance(candidate, dict):
                report = WeeklyFromDaily.model_validate(candidate)
                revised_day = next(day for day in report.days if day.day == request.day)
                return self.work.finish(
                    claimed,
                    stage="verify",
                    candidate_fingerprint=report.fingerprint,
                    progress={
                        "phase": "prepared",
                        "candidate_recorded_microseconds": report.recorded_microseconds,
                        "candidate_coverage": report.coverage,
                        "candidate_day": revised_day.model_dump(mode="json"),
                    },
                )
            return self.work.finish(claimed, progress={"phase": "building"})
        if claimed.stage == "verify":
            if claimed.candidate_fingerprint is None:
                raise DomainError("CONFLICT", "Prepared report has no fixed candidate", 409)
            result = verify_day_revision(
                self.schedules,
                definition,
                request.day,
                request.revision_id,
                expected_fingerprint=claimed.candidate_fingerprint,
                transaction_timeout_ms=self.timeout_ms,
                record=True,
            )
            fingerprint = result.get("saved_verification_fingerprint")
            if not isinstance(fingerprint, str):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Report verification was not saved", 503
                )
            return self.work.finish(
                claimed,
                stage="seal",
                verified_fingerprint=fingerprint,
                progress={"phase": "verified"},
            )
        if claimed.stage != "seal" or claimed.verified_fingerprint is None:
            raise DomainError("CONFLICT", "Report preparation stage differs", 409)
        verified = self.schedules.read_verified_revision(
            definition, request.day, request.revision_id
        )
        if (verified.fingerprint, verified.candidate.fingerprint) != (
            claimed.verified_fingerprint,
            claimed.candidate_fingerprint,
        ):
            raise DomainError("CONFLICT", "Saved report verification differs", 409)
        target = revision_coverage_target(definition, original, request.day, request.revision_id)
        day = next(day for day in verified.candidate.days if day.day == request.day)
        seal = SealCompletedBuild(
            plan_id=target.plan_id,
            expected_snapshot_fingerprint=day.snapshot_fingerprint,
            before=original.report.end_at,
            timezone=original.report.query.timezone,
        )
        action = self.maintenance.inspect(seal)
        context = BuildProofMaintenanceContext(request_id="report-correction-proof-maintenance")
        if action.state == "needs_seal":
            self.maintenance.seal(context, seal)
        elif action.next_batch is not None:
            self.maintenance.retire(context, action.next_batch)
        else:
            with self.work.sessions() as db:
                transaction_budget(db, 1000, 3000, 12000)
                if sources.day_source(db, actor, definition, day).changed:
                    raise DomainError(
                        "REPORT_SOURCE_CHANGED", "New evidence arrived during preparation", 409
                    )
            return self.work.finish(claimed, state="ready", progress={"phase": "ready"})
        return self.work.finish(claimed, progress={"phase": "sealing"})
