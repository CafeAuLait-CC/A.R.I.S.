"""One reversible cursor step around the domains' existing bounded maintenance actions."""

from datetime import datetime, time, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from aris.apps.composition.closed_layout_log_retention import ClosedLayoutLogRetention
from aris.apps.composition.closed_ledger_retention import authoritative_closed_days
from aris.apps.composition.coverage_day_retention import CoverageDayLogExpiry
from aris.apps.composition.coverage_log_retention import CoverageLogRetention
from aris.apps.composition.daily_coverage import verify_daily_coverage
from aris.apps.composition.day_detail_retention import retire_verified_day_detail
from aris.apps.composition.day_refresh_retention import DayRefreshLogExpiry
from aris.apps.composition.derived_log_retention import DerivedLogRetention
from aris.apps.composition.enqueued_log_retention import EnqueuedLogRetention
from aris.apps.composition.handoff_source_discovery import HandoffSourceDiscovery
from aris.apps.composition.prepared_log_retention import PreparedLogRetention
from aris.apps.composition.progress_log_retention import ProgressLogRetention
from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
from aris.apps.composition.verified_week_retention import (
    PREFIX_LIMITS,
    retire_next_verified_week_batch,
)
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.modules.lyra.acceptance_retirement_service import AcceptanceArtifactMaintenance
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.closed_ledger_service import ClosedLedgerMaintenance
from aris.modules.lyra.coverage_day_retirement_service import CoverageDayMaintenance
from aris.modules.lyra.daily_aggregate_service import DailyAggregateArtifactMaintenance
from aris.modules.lyra.day_detail_schemas import DayDetailMaintenanceContext, DayDetailTarget
from aris.modules.lyra.day_detail_service import DayDetailMaintenance
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.derivation_retirement_service import DerivationArtifactMaintenance
from aris.modules.lyra.empty_position_service import EmptyTracePositionMaintenance
from aris.modules.lyra.entry_retirement_service import LedgerEntryArtifactMaintenance
from aris.modules.lyra.handoff_proof_maintenance import HandoffProofMaintenance
from aris.modules.lyra.method_closure_schemas import AccountingHandoffClosure
from aris.modules.lyra.operation_retirement_service import LedgerOperationArtifactMaintenance
from aris.modules.lyra.pipeline_retirement_service import PipelineBatchRowMaintenance
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.segment_retirement_service import SegmentSetArtifactMaintenance
from aris.modules.lyra.trace_capsule_service import TraceCapsuleDetailMaintenance
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.trace_retirement_service import TraceArtifactMaintenance
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.week_retention_work_schemas import (
    REVIEW_WAIT_BLOCKERS,
    RetentionStep,
    WeekRetentionRequest,
)
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.lyra.window_retirement_service import WindowDetailMaintenance
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.nova.report_correction_maintenance import (
    ReportCorrectionMaintenance,
    review_week_maintenance_sources,
)
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from aris.modules.vega.receipt_compaction_service import VegaReceiptMaintenance


class WeeklyRetentionWorkflow:
    def __init__(
        self,
        schedules: CoverageScheduleService,
        work: WeekRetentionWorkService,
        plans: tuple[CoverageScheduleDefinition, ...],
        *,
        transaction_timeout_ms: int = 30000,
        day_details_enabled: bool = False,
        keep_complete_detail_weeks: int = 1,
        derivation_artifacts_enabled: bool = False,
        acceptance_artifacts_enabled: bool = False,
        trace_artifacts_enabled: bool = False,
        segment_artifacts_enabled: bool = False,
        legacy_window_details_enabled: bool = False,
        ledger_operation_artifacts_enabled: bool = False,
        ledger_entry_artifacts_enabled: bool = False,
        daily_aggregate_artifacts_enabled: bool = False,
        ledger_prefix_rows_enabled: bool = False,
        normal_progress_logs_enabled: bool = False,
        trace_capsule_details_enabled: bool = False,
        empty_trace_positions_enabled: bool = False,
        pipeline_batch_rows_enabled: bool = False,
        prepared_progress_logs_enabled: bool = False,
        coverage_progress_logs_enabled: bool = False,
        coverage_day_details_enabled: bool = False,
        derivation_progress_logs_enabled: bool = False,
        enqueued_progress_logs_enabled: bool = False,
        closed_layout_logs_enabled: bool = False,
        enqueued_progress_layout_method: StableResidencyLayoutMethod | None = None,
    ) -> None:
        if (
            {plan.id for plan in plans} != set(work.plan_ids)
            or len(plans) != len(work.plan_ids)
            or schedules.sessions.kw.get("bind") is not work.sessions.kw.get("bind")
            or any(not plan.daily_rollups for plan in plans)
        ):
            raise ValueError(
                "Retention workflow requires the same explicit daily plans and database"
            )
        if type(transaction_timeout_ms) is not int or not 1000 <= transaction_timeout_ms <= 300000:
            raise ValueError("Retention verification requires a bounded transaction budget")
        if work.lease_seconds * 1000 <= transaction_timeout_ms + 45000:
            raise ValueError("Retention lease must outlive verification and maintenance budgets")
        self.schedules, self.work = schedules, work
        self.plans = {plan.id: plan for plan in plans}
        self.transaction_timeout_ms = transaction_timeout_ms
        self.builds = CompletedBuildMaintenance(work.sessions, clock=schedules.clock)
        self.handoff_sources = HandoffSourceDiscovery(
            self.builds, plans, self.accounting_source_closed, retry_seconds=work.retry_seconds
        )
        self.receipts = VegaReceiptMaintenance(work.sessions)
        self.day_details = DayDetailMaintenance(
            work.sessions,
            work.plan_ids,
            enabled=day_details_enabled,
            keep_complete_weeks=keep_complete_detail_weeks,
            clock=schedules.clock,
            expire_refreshes=DayRefreshLogExpiry(),
        )
        if derivation_artifacts_enabled and not day_details_enabled:
            raise ValueError("Derivation retirement requires verified day detail retirement")
        self.derivation_artifacts = DerivationArtifactMaintenance(
            work.sessions,
            tuple(
                DerivationRetentionPlan(
                    plan_id=plan.id,
                    definition_fingerprint=plan.fingerprint,
                    source={
                        "agent_id": plan.configuration.trace.agent_id,
                        "node_id": plan.configuration.trace.node_id,
                    },
                    timezone=plan.calendar.timezone,
                    keep_complete_weeks=keep_complete_detail_weeks,
                )
                for plan in plans
            ),
            enabled=derivation_artifacts_enabled,
            clock=schedules.clock,
            wakeup=lambda db, plan: notify_database_work(db, RETENTION_WAKE_CHANNEL, plan),
        )
        if ledger_prefix_rows_enabled and not (
            daily_aggregate_artifacts_enabled
            and ledger_entry_artifacts_enabled
            and ledger_operation_artifacts_enabled
        ):
            raise ValueError("Ledger row retirement requires the verified body and day successors")
        self.closed_ledger = ClosedLedgerMaintenance(
            work.sessions,
            tuple(self.derivation_artifacts.plans.values()),
            {
                p.id: ActorContext(
                    actor_id=p.calendar.owner_id, request_id="closed-ledger-maintenance"
                )
                for p in plans
            },
            enabled=ledger_prefix_rows_enabled,
            clock=schedules.clock,
            authoritative_days=lambda db, proof: authoritative_closed_days(
                db, schedules, self.plans[proof.plan.plan_id], proof
            ),
        )
        if normal_progress_logs_enabled and not ledger_prefix_rows_enabled:
            raise ValueError(
                "Normal progress retirement requires completed ledger-prefix retention"
            )
        self.progress_logs = ProgressLogRetention(
            work.sessions,
            tuple(self.derivation_artifacts.plans.values()),
            enabled=normal_progress_logs_enabled,
            clock=schedules.clock,
        )
        if daily_aggregate_artifacts_enabled and not day_details_enabled:
            raise ValueError("Daily aggregates require verified day detail retirement")
        self.daily_aggregate_artifacts = DailyAggregateArtifactMaintenance(
            work.sessions,
            tuple(self.derivation_artifacts.plans.values()),
            enabled=daily_aggregate_artifacts_enabled,
            clock=schedules.clock,
            wakeup=lambda db, plan: notify_database_work(db, RETENTION_WAKE_CHANNEL, plan),
        )
        if ledger_operation_artifacts_enabled and not derivation_artifacts_enabled:
            raise ValueError("Ledger operation retirement requires completed derivation retirement")
        self.ledger_operation_artifacts = LedgerOperationArtifactMaintenance(
            work.sessions,
            tuple(self.derivation_artifacts.plans.values()),
            enabled=ledger_operation_artifacts_enabled,
            clock=schedules.clock,
            wakeup=lambda db, plan: notify_database_work(db, RETENTION_WAKE_CHANNEL, plan),
        )
        if ledger_entry_artifacts_enabled and not derivation_artifacts_enabled:
            raise ValueError("Ledger entry retirement requires completed derivation retirement")
        self.ledger_entry_artifacts = LedgerEntryArtifactMaintenance(
            work.sessions,
            tuple(self.derivation_artifacts.plans.values()),
            enabled=ledger_entry_artifacts_enabled,
            clock=schedules.clock,
            wakeup=lambda db, plan: notify_database_work(db, RETENTION_WAKE_CHANNEL, plan),
        )
        if acceptance_artifacts_enabled and not derivation_artifacts_enabled:
            raise ValueError("Acceptance retirement requires completed derivation retirement")
        self.acceptance_artifacts = AcceptanceArtifactMaintenance(
            work.sessions,
            tuple(self.derivation_artifacts.plans.values()),
            enabled=acceptance_artifacts_enabled,
            clock=schedules.clock,
            wakeup=lambda db, plan: notify_database_work(db, RETENTION_WAKE_CHANNEL, plan),
        )
        if trace_artifacts_enabled and not acceptance_artifacts_enabled:
            raise ValueError("Trace retirement requires completed acceptance retirement")
        self.trace_artifacts = TraceArtifactMaintenance(
            work.sessions,
            tuple(
                TraceRetentionPlan.model_validate(
                    {
                        **self.derivation_artifacts.plans[plan.id].model_dump(),
                        "trace": plan.configuration.trace,
                    }
                )
                for plan in plans
            ),
            enabled=trace_artifacts_enabled,
            clock=schedules.clock,
            wakeup=lambda db, plan: notify_database_work(db, RETENTION_WAKE_CHANNEL, plan),
        )
        self.segment_artifacts = SegmentSetArtifactMaintenance(
            work.sessions, self.trace_artifacts, enabled=segment_artifacts_enabled
        )
        if trace_capsule_details_enabled and not (
            ledger_prefix_rows_enabled and segment_artifacts_enabled
        ):
            raise ValueError(
                "Trace capsule detail exit requires completed ledger and segment exits"
            )
        self.trace_capsules = TraceCapsuleDetailMaintenance(
            work.sessions,
            self.trace_artifacts,
            enabled=trace_capsule_details_enabled,
            closed_deadline=self.closed_ledger.next_due_at,
        )
        if empty_trace_positions_enabled and not trace_capsule_details_enabled:
            raise ValueError("Nonresident position exit requires the original named source phase")
        self.empty_positions = EmptyTracePositionMaintenance(
            work.sessions,
            self.trace_artifacts,
            enabled=empty_trace_positions_enabled,
            closed_deadline=self.closed_ledger.next_due_at,
        )
        self.coverage_logs = CoverageLogRetention(
            work.sessions,
            tuple(self.trace_artifacts.plans.values()),
            enabled=coverage_progress_logs_enabled,
            clock=schedules.clock,
        )
        if coverage_day_details_enabled and not (
            day_details_enabled and ledger_prefix_rows_enabled
        ):
            raise ValueError(
                "Coverage day retirement requires saved-day and closed-prefix successors"
            )
        self.coverage_days = CoverageDayMaintenance(
            work.sessions,
            tuple(self.trace_artifacts.plans.values()),
            CoverageDayLogExpiry(),
            enabled=coverage_day_details_enabled,
            clock=schedules.clock,
        )
        self.pipeline_batches = PipelineBatchRowMaintenance(
            work.sessions, self.trace_capsules, enabled=pipeline_batch_rows_enabled
        )
        if prepared_progress_logs_enabled and not pipeline_batch_rows_enabled:
            raise ValueError("Prepared progress requires actual pipeline row retirement")
        self.prepared_logs = PreparedLogRetention(
            work.sessions,
            tuple(self.trace_artifacts.plans.values()),
            enabled=prepared_progress_logs_enabled,
            clock=schedules.clock,
        )
        if derivation_progress_logs_enabled and not (
            ledger_prefix_rows_enabled and segment_artifacts_enabled
        ):
            raise ValueError(
                "Derived log retirement requires completed source and ledger retention"
            )
        self.derived_logs = DerivedLogRetention(
            work.sessions,
            tuple(self.trace_artifacts.plans.values()),
            enabled=derivation_progress_logs_enabled,
            clock=schedules.clock,
        )
        if enqueued_progress_logs_enabled and not (
            ledger_prefix_rows_enabled
            and segment_artifacts_enabled
            and enqueued_progress_layout_method is not None
        ):
            raise ValueError("Enqueued progress requires closed source and original layout method")
        self.enqueued_logs = EnqueuedLogRetention(
            work.sessions,
            tuple(self.trace_artifacts.plans.values()),
            enabled=enqueued_progress_logs_enabled,
            layout_method=enqueued_progress_layout_method,
            clock=schedules.clock,
        )
        if closed_layout_logs_enabled and not (
            enqueued_progress_logs_enabled and derivation_progress_logs_enabled
        ):
            raise ValueError("Closed layout logs require dispatch and derivation cleanup")
        self.closed_layout_logs = ClosedLayoutLogRetention(
            work.sessions,
            tuple(self.trace_artifacts.plans.values()),
            enabled=closed_layout_logs_enabled,
            layout_method=enqueued_progress_layout_method,
            clock=schedules.clock,
        )
        self.legacy_window_details = WindowDetailMaintenance(
            work.sessions, self.segment_artifacts, enabled=legacy_window_details_enabled
        )

    def discover(self) -> tuple[int, bool]:
        seen = 0
        more = self.handoff_sources.step()
        for definition in self.plans.values():
            after = self.work.latest_week(definition.id)
            reports = self.schedules.published_daily_results(definition, after_week=after)
            for report in reports:
                trace = definition.configuration.trace
                self.work.register(
                    WeekRetentionRequest(
                        plan_id=definition.id,
                        definition_fingerprint=definition.fingerprint,
                        source={"agent_id": trace.agent_id, "node_id": trace.node_id},
                        week=report.week,
                        report_fingerprint=report.fingerprint,
                    )
                )
                seen += 1
            more |= len(reports) == 8
        return seen, more

    def accounting_source_closed(self, db: Session, closure: AccountingHandoffClosure) -> None:
        definitions = {
            p.id: p
            for p in self.plans.values()
            if p.configuration
            in (
                closure.predecessor,
                closure.successor,
            )
        }
        if not definitions:
            return
        changed = False
        for work in RetentionWorkRepository(db).recent(tuple(definitions), 8):
            definition = definitions.get(work.request.plan_id)
            if definition is None or work.request.definition_fingerprint != definition.fingerprint:
                raise DomainError("CONFLICT", "Accounting closure retention binding differs", 409)
            changed |= self.work.review_source_changed_in_transaction(
                db, work.request, "accounting_source"
            )
        if changed:
            for id in definitions:
                notify_database_work(db, RETENTION_WAKE_CHANNEL, str(id))

    def __call__(self, request: WeekRetentionRequest) -> RetentionStep:
        definition = self.plans.get(request.plan_id)
        if definition is None or (
            request.definition_fingerprint != definition.fingerprint
            or request.source.agent_id != definition.configuration.trace.agent_id
            or request.source.node_id != definition.configuration.trace.node_id
        ):
            raise DomainError("CONFLICT", "Retention work differs from configured source", 409)
        reviewed, inventory = review_week_maintenance_sources(
            self.schedules, definition, request.week
        )
        stored = self.work.exact(request.id)
        if inventory.active_work_ids:
            return RetentionStep(
                state="waiting",
                stage=stored.stage,
                reason="WAITING_REPORT_CORRECTIONS",
                next_due_at=self.schedules.clock() + timedelta(seconds=self.work.retry_seconds),
                detail=stored.detail,
            )
        if reviewed.report_fingerprint != request.report_fingerprint:
            raise DomainError("CONFLICT", "Published retention report changed", 409)
        unverified = tuple(
            day for day in reviewed.pending_days if day not in inventory.revised_days
        )
        if unverified:
            day = unverified[0]
            verify_daily_coverage(
                self.schedules,
                definition,
                day,
                record=True,
                transaction_timeout_ms=self.transaction_timeout_ms,
            )
            return RetentionStep(
                state="ready", stage="verify", detail={"verified_day": day.isoformat()}
            )
        period = weekly_report_period(definition.calendar, request.week)
        targets = daily_coverage_targets(definition, request.week)
        if stored.stage == "details":
            return self._retire_day(request, definition, inventory)
        cursor = stored.detail.get("proof_day_index", 0)
        if type(cursor) is not int or not 0 <= cursor <= len(targets):
            raise DomainError("CONFLICT", "Retention proof cursor is inconsistent", 409)
        if cursor < len(targets):
            target = targets[cursor]
            check = next(
                (check for check in reviewed.checked_days if check.day == target.day), None
            )
            original_day = next(
                day for day in inventory.original.report.days if day.day == target.day
            )
            if check is None and target.day not in inventory.revised_days:
                raise DomainError("CONFLICT", "Retained reporting day is not checked", 409)
            selection = SealCompletedBuild(
                plan_id=target.plan_id,
                expected_snapshot_fingerprint=original_day.snapshot_fingerprint,
                before=period.end_at,
                timezone=definition.calendar.timezone,
            )
            status = self.builds.inspect(selection)
            build_context = BuildProofMaintenanceContext(
                request_id="weekly-work-" + str(request.id)
            )
            if status.state == "needs_seal":
                self.builds.seal(build_context, selection)
                return RetentionStep(
                    state="ready",
                    stage="proofs",
                    detail={"proof_day_index": cursor, "action": "sealed_completed_build"},
                )
            if status.next_batch is not None:
                proof_receipt = self.builds.retire(build_context, status.next_batch)
                return RetentionStep(
                    state="ready",
                    stage="proofs",
                    detail={
                        "proof_day_index": cursor,
                        "action": "retired_working_proofs",
                        "retired_steps": 0
                        if proof_receipt.duplicate
                        else proof_receipt.retired_steps,
                    },
                )
            return RetentionStep(
                state="ready",
                stage="proofs",
                detail={"proof_day_index": cursor + 1, "action": "checked_completed_day"},
            )
        payload_context = PayloadRetirementContext(request_id="weekly-work-" + str(request.id))
        correction_index = stored.detail.get("correction_proof_index", 0)
        if stored.detail.get("correction_inventory") != inventory.fingerprint:
            correction_index = 0
        if type(correction_index) is not int or not 0 <= correction_index <= len(
            inventory.candidates
        ):
            raise DomainError("CONFLICT", "Correction proof cursor is inconsistent", 409)
        continuation = {
            "proof_day_index": cursor,
            "correction_proof_index": correction_index,
            "correction_inventory": inventory.fingerprint,
        }
        if correction_index < len(inventory.candidates):
            item = inventory.candidates[correction_index]
            seal = SealCompletedBuild(
                plan_id=item.target.plan_id,
                expected_snapshot_fingerprint=item.source.snapshot_fingerprint,
                before=period.end_at,
                timezone=definition.calendar.timezone,
            )
            status = self.builds.inspect(seal)
            context = BuildProofMaintenanceContext(
                request_id="weekly-correction-" + str(request.id)
            )
            if status.state == "needs_seal":
                self.builds.seal(context, seal)
            elif status.next_batch is not None:
                self.builds.retire(context, status.next_batch)
            else:
                continuation["correction_proof_index"] = correction_index + 1
            return RetentionStep(state="ready", stage="proofs", detail=continuation)
        handoff = HandoffProofMaintenance(
            self.builds, on_closed=self.accounting_source_closed
        ).step(
            BuildProofMaintenanceContext(request_id="weekly-handoff-" + str(request.id)),
            definition.configuration,
            before=period.end_at,
            timezone=definition.calendar.timezone,
        )
        if handoff is not None:
            return RetentionStep(
                state="ready",
                stage="proofs",
                detail={
                    **continuation,
                    "action": handoff.action,
                    "retired_steps": handoff.retired_steps,
                },
            )
        pending = self.receipts.prepare(request.source, UUID(int=0))
        if pending is not None:
            operation = uuid5(
                NAMESPACE_URL,
                f"aris.receipt-compaction/{request.source.agent_id}/{request.source.node_id}/"
                f"{pending.first_seq}/{pending.through_seq}/{pending.block_fingerprint}",
            )
            pending = pending.model_copy(update={"id": operation})
            compaction_receipt = self.receipts.compact(
                payload_context, pending, wait_for_source=False
            )
            return RetentionStep(
                state="ready",
                stage="payloads",
                detail={
                    **continuation,
                    "proof_day_index": cursor,
                    "action": "compacted_receipts",
                    "compacted_receipts": 0
                    if compaction_receipt.duplicate
                    else compaction_receipt.compacted_receipts,
                },
            )
        result = retire_next_verified_week_batch(
            self.schedules,
            definition,
            payload_context,
            week=request.week,
            expected_report_fingerprint=request.report_fingerprint,
            successor_definitions=tuple(self.plans.values()),
            max_batches=4,
        )
        if result.receipt is not None:
            return RetentionStep(
                state="ready",
                stage="payloads",
                detail={
                    **continuation,
                    "proof_day_index": cursor,
                    "action": "retired_payloads",
                    "retired_payloads": result.retired_payloads,
                    "retirement_batches": len(result.receipts),
                    "through_seq": result.receipt.through_seq,
                },
            )
        if result.state == "complete":
            if self.day_details.enabled:
                return RetentionStep(
                    state="ready",
                    stage="details",
                    detail={
                        **continuation,
                        "proof_day_index": cursor,
                        "detail_day_index": 0,
                        "action": "verified_week_source_complete",
                    },
                )
            return RetentionStep(
                state="completed",
                stage="done",
                detail={"action": "verified_week_payloads_and_receipts_complete"},
            )
        preview = result.preview
        fatal = set(preview.blockers) - PREFIX_LIMITS
        if fatal & {
            "packets_outside_daily_freeze",
            "daily_archive_boundaries_missing",
            "late_arrivals_need_review",
        }:
            return RetentionStep(
                state="failed",
                stage="payloads",
                reason="WEEK_EVIDENCE_REVIEW_REQUIRED",
                detail={**continuation, "blockers": list(preview.blockers)},
            )
        if "coverage_build_check_incomplete" in fatal:
            return RetentionStep(
                state="failed",
                stage="payloads",
                reason="RETENTION_INVENTORY_INCOMPLETE",
                detail=continuation,
            )
        now = self.schedules.clock()
        due = now + timedelta(seconds=self.work.retry_seconds)
        reason = "WAITING_SOURCE_PROGRESS"
        prefix, observations = preview.payload_prefix, preview.observations
        if preview.successor_report_fingerprint is None and (
            "checkpoint_replay_anchor" in preview.blockers
            or "week_overlaps_required_source" in preview.blockers
        ):
            following = weekly_report_period(definition.calendar, request.week + timedelta(days=7))
            due = max(due, following.scheduled_for)
            reason = "WAITING_SUCCESSOR_CHECKPOINT"
        if prefix is not None and prefix.stop_reason == "outside_observation_window":
            reason = "WAITING_EARLIER_WEEK"
            if (
                definition.session_occupancy
                and preview.successor_report_fingerprint is None
                and observations is not None
                and observations.first_seq == prefix.stopped_before_seq
            ):
                following = weekly_report_period(
                    definition.calendar, request.week + timedelta(days=7)
                )
                due = max(due, following.scheduled_for)
                reason = "WAITING_SUCCESSOR_CONTEXT"
        for review_reason, blocker in REVIEW_WAIT_BLOCKERS.items():
            if blocker in fatal:
                reason = review_reason
                due = now + timedelta(days=1)
                break
        wait_detail = {**continuation, "blockers": list(preview.blockers)}
        if reason == "WAITING_EARLIER_WEEK" and prefix is not None:
            wait_detail["earlier_week_seq"] = prefix.stopped_before_seq
        return RetentionStep(
            state="waiting",
            stage="payloads",
            reason=reason,
            next_due_at=due,
            detail=wait_detail,
        )

    def _retire_day(
        self,
        request: WeekRetentionRequest,
        definition: CoverageScheduleDefinition,
        inventory: ReportCorrectionMaintenance,
    ) -> RetentionStep:
        if not self.day_details.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Day detail maintenance is paused", 503)
        stored = self.work.exact(request.id)
        index = stored.detail.get("detail_day_index", 0)
        targets = inventory.day_targets(definition, inventory.original)
        deferred = stored.detail.get("deferred_shared_detail_index")
        if stored.detail.get("detail_inventory") != inventory.fingerprint:
            index = 0
            deferred = None
        if deferred is not None and (type(deferred) is not int or not 0 <= deferred < len(targets)):
            raise DomainError("CONFLICT", "Deferred reporting day cursor is inconsistent", 409)
        if type(index) is not int or not 0 <= index <= len(targets):
            raise DomainError("CONFLICT", "Day detail cursor is inconsistent", 409)
        detail = {
            "proof_day_index": 7,
            "detail_day_index": index,
            "detail_inventory": inventory.fingerprint,
        }
        eligible = datetime.combine(
            request.week + timedelta(weeks=self.day_details.keep_complete_weeks + 1),
            time.min,
            ZoneInfo(definition.calendar.timezone),
        )
        if self.schedules.clock() < eligible:
            return RetentionStep(
                state="waiting",
                stage="details",
                reason="WAITING_DETAIL_RETENTION_PERIOD",
                next_due_at=eligible,
                detail=detail,
            )
        if deferred is not None:
            detail["deferred_shared_detail_index"] = deferred
        if index == len(targets):
            if deferred is not None:
                detail.pop("deferred_shared_detail_index")
                return RetentionStep(
                    state="waiting",
                    stage="details",
                    reason="WAITING_SHARED_WEEK_REVIEW",
                    next_due_at=self.schedules.clock() + timedelta(days=1),
                    detail={**detail, "detail_day_index": deferred},
                )
            return RetentionStep(
                state="completed",
                stage="done",
                detail={**detail, "action": "verified_week_source_and_details_complete"},
            )
        item = targets[index]
        target, checked = item.target, item.source
        if stored.lease_token is None:
            raise DomainError("CONFLICT", "Day detail source or work lease is unavailable", 409)
        try:
            result = retire_verified_day_detail(
                self.schedules,
                definition,
                self.day_details,
                DayDetailMaintenanceContext(
                    request_id="weekly-work-" + str(request.id),
                    lease_token=stored.lease_token,
                ),
                DayDetailTarget(
                    work_id=request.id,
                    node_id=request.source.node_id,
                    week=request.week,
                    timezone=definition.calendar.timezone,
                    build_plan_id=target.plan_id,
                    snapshot_id=target.snapshot_id,
                    expected_snapshot_fingerprint=checked.snapshot_fingerprint,
                    expected_rollup_fingerprint=checked.rollup_fingerprint,
                    expected_report_fingerprint=request.report_fingerprint,
                ),
                transaction_timeout_ms=self.transaction_timeout_ms,
                successor_definitions=tuple(self.plans.values()),
            )
        except DomainError as error:
            if error.code != "SHARED_DAY_DETAIL_REQUIRED":
                raise
            return RetentionStep(
                state="ready",
                stage="details",
                detail={
                    **detail,
                    "detail_day_index": index + 1,
                    "deferred_shared_detail_index": deferred if deferred is not None else index,
                    "action": "deferred_shared_day_detail",
                },
            )
        return RetentionStep(
            state="ready",
            stage="details",
            detail={
                **detail,
                "detail_day_index": index + 1,
                "action": "retired_day_detail",
                "retired_day_details": 0 if result.duplicate else 1,
                "retired_detail_bytes": 0
                if result.duplicate
                else result.receipt.original_canonical_bytes
                - result.receipt.replacement_canonical_bytes,
            },
        )
