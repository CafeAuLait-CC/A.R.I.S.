"""Finite, durable report preparation; source packets are never altered here."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid5

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction, transaction_savepoint
from aris.core.db_wakeup import notify_database_work
from aris.modules.lyra.build_abandonment_schemas import (
    AbandonCoverageBuild,
    BuildAbandonmentContext,
)
from aris.modules.lyra.build_abandonment_service import (
    abandon_coverage_build_in_transaction,
    can_abandon_coverage_build_in_transaction,
)
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.daily_coverage_calendar import revision_coverage_target
from aris.modules.nova.report_correction_repo import (
    ReportCorrectionWorkRepository,
    ReportPublicationRepository,
)
from aris.modules.nova.report_correction_schemas import (
    MAX_CORRECTION_JOBS_PER_REPORT,
    CancelReportCorrection,
    CorrectionStage,
    CorrectionState,
    PrepareReportCorrection,
    ReportCorrectionRequest,
    ReportCorrectionWork,
    ReportVersionReference,
    StoredReportPublication,
)
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.vega.archive_guard_service import lock_archive_retirement_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


@dataclass(frozen=True)
class ReportCorrectionWorkspace:
    definition: CoverageScheduleDefinition
    original: DailyCoveragePeriodResult
    current: StoredReportPublication | None
    works: tuple[ReportCorrectionWork, ...]
    history: tuple[StoredReportPublication, ...]
    next_before_revision: int | None


class ReportCorrectionWorkService:
    def __init__(self, sources: ReportCorrectionSources, *, enabled: bool = False) -> None:
        self.sources, self.sessions, self.enabled = sources, sources.sessions, enabled

    def require_writer(self) -> None:
        if not self.enabled:
            raise DomainError("NOT_FOUND", "Report corrections are not enabled", 404)

    def _execution(self, db: Session, execution: CommandExecution, node_id: str) -> None:
        self.require_writer()
        if execution.scope != AccessScope(type="node", id=node_id):
            raise DomainError("PERMISSION_DENIED", "Report correction scope differs", 403)
        self.sources.require(db, execution, node_id)
        if execution.execution_deadline and self.sources.now() >= execution.execution_deadline:
            raise DomainError("EXECUTION_EXPIRED", "Report correction deadline passed", 409)

    def prepare_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        query: PrepareReportCorrection,
    ) -> dict[str, JsonValue]:
        query = PrepareReportCorrection.model_validate(query.model_dump(mode="json"))
        plan = self.sources.definition(query.plan_id)
        if execution.actor_id != principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Report correction actor differs", 403)
        transaction_budget(db, 1000, 3000, 12000)
        with transaction_savepoint(db):
            self._execution(db, execution, plan.calendar.scope.id)
            source = UsageArchiveHeadQuery(
                agent_id=plan.configuration.trace.agent_id, node_id=plan.calendar.scope.id
            )
            lock_archive_retirement_in_transaction(db, source)
            publications = ReportPublicationRepository(db)
            publications.lock(query.original.id)
            plan, original = self.sources.original(db, execution, query.plan_id, query.original)
            current = self.sources.current(db, original)
            if (current.reference if current else None) != query.expected_current:
                raise DomainError("CONFLICT", "The selected report changed; open it again", 409)
            effective = current.report if current else original.report
            day = next((day for day in effective.days if day.day == query.day), None)
            if day is None:
                raise DomainError("NOT_FOUND", "Reporting day is unavailable", 404)
            repo = ReportCorrectionWorkRepository(db)
            existing = repo.command(execution.command_id)
            if existing is not None:
                req = existing.request
                if (req.plan_id, req.original, req.day, req.prepared_by) != (
                    query.plan_id,
                    query.original,
                    query.day,
                    execution.actor_id,
                ):
                    raise DomainError("CONFLICT", "Preparation command differs", 409)
                return self.receipt(existing, reused=True)
            known = repo.for_report(None, original.id)
            active = next(
                (
                    v
                    for v in known
                    if v.request.day == query.day and v.state in {"pending", "running"}
                ),
                None,
            )
            if active is not None:
                if active.request.namespace != self.sources.namespace:
                    raise DomainError("CONFLICT", "Another workspace is preparing this day", 409)
                return self.receipt(active, reused=True)
            state = self.sources.day_source(db, execution, plan, day, freeze_ledger=True)
            baseline = ReportVersionReference(
                id=day.snapshot_id, fingerprint=day.snapshot_fingerprint
            )
            if not state.changed:
                prior = next(
                    (
                        v
                        for v in reversed(known)
                        if v.state == "no_changes" and v.request.baseline_day == baseline
                    ),
                    None,
                )
                if prior:
                    return self.receipt(prior, reused=True)
            else:
                self.sources.protect_rebuild(db, state)
                retryable = next(
                    (
                        v
                        for v in reversed(known)
                        if v.state == "failed"
                        and v.candidate_fingerprint is None
                        and v.request.baseline_day == baseline
                        and v.request.prepared_by == execution.actor_id
                        and v.request.namespace == self.sources.namespace
                    ),
                    None,
                )
                if retryable is not None:
                    resumed = self._updated(
                        retryable,
                        now=self.sources.now(),
                        state="pending",
                        stage="prepare",
                        available_at=self.sources.now(),
                        reason=None,
                        consecutive_failures=0,
                    )
                    if not repo.replace(retryable, resumed, now=self.sources.now()):
                        raise DomainError("CONFLICT", "Preparation retry changed", 409)
                    notify_database_work(db, "aris_report_corrections", "changed")
                    self._execution(db, execution, plan.calendar.scope.id)
                    return self.receipt(resumed, reused=True)
            if len(known) >= MAX_CORRECTION_JOBS_PER_REPORT:
                raise DomainError(
                    "REPORT_CORRECTION_LIMIT", "This report has reached its preparation limit", 409
                )
            now, id = (
                self.sources.now(),
                uuid5(execution.command_id, "aris.nova.report-correction-work"),
            )
            draft = ReportCorrectionRequest.model_construct(
                id=id,
                namespace=self.sources.namespace,
                plan_id=plan.id,
                definition_fingerprint=plan.fingerprint,
                node_id=plan.calendar.scope.id,
                original=query.original,
                baseline_day=baseline,
                expected_publication=query.expected_current,
                day=query.day,
                revision_id=uuid5(id, "daily-revision"),
                prepared_by=execution.actor_id,
                command_id=execution.command_id,
                request_id=execution.request_id,
                fingerprint="0" * 64,
            )
            request = ReportCorrectionRequest.model_validate(
                {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
            )
            work = ReportCorrectionWork(
                request=request,
                state="pending" if state.changed else "no_changes",
                stage="prepare" if state.changed else "complete",
                created_at=now,
                updated_at=now,
                available_at=now if state.changed else None,
                attempts=0,
                consecutive_failures=0,
                steps=0,
                reason=None if state.changed else "SOURCE_UNCHANGED",
            )
            repo.insert(work)
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(execution.actor_id),
                    action="usage.report_preparation",
                    target=str(id),
                    request_id=execution.request_id,
                    recorded_at=now,
                    changes={
                        "original_report_id": str(original.id),
                        "day": query.day.isoformat(),
                        "state": work.state,
                        "source_fingerprint": baseline.fingerprint,
                    },
                )
            )
            if state.changed:
                # Delivered on commit; idle workers otherwise sleep until their real due time.
                notify_database_work(db, "aris_report_corrections", "changed")
            self._execution(db, execution, plan.calendar.scope.id)
            return self.receipt(work, reused=False)

    @staticmethod
    def receipt(work: ReportCorrectionWork, *, reused: bool) -> dict[str, JsonValue]:
        return {
            "work_id": str(work.request.id),
            "state": work.state,
            "reused": reused,
            "original_report_id": str(work.request.original.id),
            "day": work.request.day.isoformat(),
        }

    def inspect_in_transaction(
        self, db: Session, actor: ActorContext, id: UUID
    ) -> ReportCorrectionWork:
        work = ReportCorrectionWorkRepository(db).get(id)
        if work is None or work.request.namespace != self.sources.namespace:
            raise DomainError("NOT_FOUND", "Report preparation was not found", 404)
        plan, _ = self.sources.original(db, actor, work.request.plan_id, work.request.original)
        if work.request.definition_fingerprint != plan.fingerprint:
            raise DomainError("CONFLICT", "Report preparation configuration changed", 409)
        return work

    def next_due(self) -> datetime | None:
        self.require_writer()
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 2000)
            return ReportCorrectionWorkRepository(db).next_due(
                self.sources.namespace.namespace, tuple(self.sources.plans)
            )

    def cancellation_in_transaction(
        self, db: Session, actor: ActorContext, query: CancelReportCorrection
    ) -> ReportCorrectionWork:
        self.require_writer()
        work = self.inspect_in_transaction(db, actor, query.work_id)
        definition, original = self.sources.original(db, actor, query.plan_id, query.original)
        if (
            work.request.plan_id != query.plan_id
            or work.request.original != query.original
            or work.state_fingerprint != query.expected_work_fingerprint
            or work.state != "failed"
            or work.candidate_fingerprint is not None
            or work.verified_fingerprint is not None
            or not self.can_stop_in_transaction(db, work, definition, original)
        ):
            raise DomainError(
                "CONFLICT", "Only the unchanged unfinished failed preparation can be stopped", 409
            )
        return work

    @staticmethod
    def _abandon_target(
        work: ReportCorrectionWork,
        definition: CoverageScheduleDefinition,
        original: DailyCoveragePeriodResult,
    ) -> AbandonCoverageBuild:
        target = revision_coverage_target(
            definition, original, work.request.day, work.request.revision_id
        )
        return AbandonCoverageBuild(
            plan_id=target.plan_id,
            source=UsageArchiveHeadQuery(
                agent_id=definition.configuration.trace.agent_id,
                node_id=definition.calendar.scope.id,
            ),
            query=target.query,
            configuration_fingerprint=definition.configuration.fingerprint,
        )

    def can_stop_in_transaction(
        self,
        db: Session,
        work: ReportCorrectionWork,
        definition: CoverageScheduleDefinition,
        original: DailyCoveragePeriodResult,
    ) -> bool:
        return (
            work.state == "failed"
            and work.candidate_fingerprint is None
            and work.verified_fingerprint is None
            and can_abandon_coverage_build_in_transaction(
                db, self._abandon_target(work, definition, original)
            )
        )

    def cancel_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        query: CancelReportCorrection,
    ) -> dict[str, JsonValue]:
        query = CancelReportCorrection.model_validate(query.model_dump(mode="json"))
        plan = self.sources.definition(query.plan_id)
        if execution.actor_id != principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Report correction actor differs", 403)
        transaction_budget(db, 1000, 3000, 12000)
        with transaction_savepoint(db):
            self._execution(db, execution, plan.calendar.scope.id)
            work = self.cancellation_in_transaction(db, execution, query)
            _, original = self.sources.original(db, execution, query.plan_id, query.original)
            now = self.sources.now()
            receipt = abandon_coverage_build_in_transaction(
                db,
                BuildAbandonmentContext(
                    actor_id=execution.actor_id,
                    command_id=execution.command_id,
                    request_id=execution.request_id,
                ),
                self._abandon_target(work, plan, original),
                now=now,
            )
            stopped = self._updated(
                work,
                now=now,
                state="cancelled",
                reason="ADMIN_CANCELLED",
                progress={**work.progress, "abandonment_fingerprint": receipt.fingerprint},
            )
            if not ReportCorrectionWorkRepository(db).replace(work, stopped, now=now):
                raise DomainError(
                    "CONFLICT", "Report preparation changed before it was stopped", 409
                )
            self._execution(db, execution, plan.calendar.scope.id)
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(execution.actor_id),
                    action="usage.report_preparation_stopped",
                    target=str(work.request.id),
                    request_id=execution.request_id,
                    recorded_at=now,
                    changes={
                        "original_report_id": str(original.id),
                        "day": str(work.request.day),
                        "abandonment_fingerprint": receipt.fingerprint,
                    },
                )
            )
            return self.receipt(stopped, reused=False)

    def workspace_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        *,
        before_revision: int | None = None,
    ) -> ReportCorrectionWorkspace:
        self.require_writer()
        if before_revision is not None and (
            type(before_revision) is not int or before_revision < 1
        ):
            raise DomainError("VALIDATION_ERROR", "Invalid report publication history cursor", 422)
        definition, report = self.sources.original(db, actor, plan_id, original)
        current = self.sources.current(db, report)
        known = ReportCorrectionWorkRepository(db).for_report(
            self.sources.namespace.namespace, report.id
        )
        history = ReportPublicationRepository(db).page(report.id, before_revision, 10)
        self.sources.require(db, actor, definition.calendar.scope.id)
        return ReportCorrectionWorkspace(
            definition=definition,
            original=report,
            current=current,
            works=known,
            history=history[:10],
            next_before_revision=history[9].revision if len(history) > 10 else None,
        )

    def claim(self) -> ReportCorrectionWork | None:
        self.require_writer()
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 3000)
            repo, now = ReportCorrectionWorkRepository(db), self.sources.now()
            value = repo.due(self.sources.namespace.namespace, tuple(self.sources.plans), now)
            if value is None:
                return None
            claimed = self._updated(
                value,
                state="running",
                now=now,
                lease_token=uuid4(),
                lease_expires_at=now + timedelta(seconds=90),
                available_at=now + timedelta(seconds=90),
                attempts=value.attempts + 1,
            )
            if not repo.replace(value, claimed, now=now, reclaim=value.state == "running"):
                return None
            commit_owned_transaction(db)
            return claimed

    def finish(
        self,
        claimed: ReportCorrectionWork,
        *,
        state: CorrectionState = "pending",
        stage: CorrectionStage | None = None,
        candidate_fingerprint: str | None = None,
        verified_fingerprint: str | None = None,
        progress: dict[str, JsonValue] | None = None,
        reason: str | None = None,
    ) -> ReportCorrectionWork:
        self.require_writer()
        with self.sessions() as db:
            transaction_budget(db, 1000, 3000, 12000)
            actor = ActorContext(
                actor_id=claimed.request.prepared_by, request_id="report-preparation-step"
            )
            self.inspect_in_transaction(db, actor, claimed.request.id)
            terminal = state in {"ready", "failed", "no_changes", "cancelled"}
            now = self.sources.now()
            value = self._updated(
                claimed,
                state=state,
                stage="complete" if terminal else (stage or claimed.stage),
                now=now,
                available_at=None if terminal else now,
                lease_token=None,
                lease_expires_at=None,
                steps=claimed.steps + 1,
                consecutive_failures=0,
                reason=reason,
                candidate_fingerprint=candidate_fingerprint or claimed.candidate_fingerprint,
                verified_fingerprint=verified_fingerprint or claimed.verified_fingerprint,
                progress={**claimed.progress, **(progress or {})},
            )
            if state == "ready":
                verified = CoverageScheduleRepository(db).verified_revision(
                    value.request.original.id, value.request.revision_id
                )
                if verified is None or (
                    verified.fingerprint,
                    verified.candidate.fingerprint,
                    verified.day,
                ) != (value.verified_fingerprint, value.candidate_fingerprint, value.request.day):
                    raise DomainError(
                        "CONFLICT", "Preparation differs from its saved verification", 409
                    )
            if not ReportCorrectionWorkRepository(db).replace(claimed, value, now=now):
                raise DomainError("CONFLICT", "Report preparation lease changed", 409)
            commit_owned_transaction(db)
            return value

    def fail(self, claimed: ReportCorrectionWork, error: DomainError) -> ReportCorrectionWork:
        """Only an unfinished task retries; permanent errors and the third failure stop."""
        self.require_writer()
        with self.sessions() as db:
            transaction_budget(db, 100, 1500, 3000)
            now = self.sources.now()
            failures = min(claimed.consecutive_failures + 1, 3)
            retry = error.status >= 500 and failures < 3
            value = self._updated(
                claimed,
                state="pending" if retry else "failed",
                stage=claimed.stage if retry else "complete",
                now=now,
                available_at=now + timedelta(seconds=30 * failures) if retry else None,
                lease_token=None,
                lease_expires_at=None,
                consecutive_failures=failures,
                reason=error.code,
            )
            if not ReportCorrectionWorkRepository(db).replace(claimed, value, now=now):
                raise DomainError("CONFLICT", "Report preparation lease changed", 409)
            commit_owned_transaction(db)
            return value

    @staticmethod
    def _updated(
        value: ReportCorrectionWork, *, now: datetime, **updates: object
    ) -> ReportCorrectionWork:
        return ReportCorrectionWork.model_validate(
            {**value.model_dump(), "updated_at": now, **updates}
        )
