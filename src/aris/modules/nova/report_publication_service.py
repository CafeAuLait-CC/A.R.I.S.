"""Explicit, append-only choices of verified daily reports; no usage posting."""

from dataclasses import dataclass
from uuid import uuid4, uuid5

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import UserPrincipal
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.weekly_from_daily import (
    WeeklyFromDaily,
    WeeklyFromDailyReader,
    WeeklySourceDay,
)
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import DailyCoveragePeriodResult
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.published_shared_day import PublishedSharedDay
from aris.modules.nova.report_correction_repo import (
    ReportCorrectionWorkRepository,
    ReportPublicationRepository,
)
from aris.modules.nova.report_correction_schemas import (
    ReportCorrectionChoice,
    SelectedReportDay,
    StoredReportPublication,
)
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.shared_week_candidates import SharedWeekCandidateService
from aris.modules.vega.archive_guard_service import lock_archive_retirement_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


@dataclass(frozen=True)
class ReportPublicationPreview:
    original: DailyCoveragePeriodResult
    current: StoredReportPublication | None
    selected_days: tuple[SelectedReportDay, ...]
    days: tuple[WeeklySourceDay, ...]
    shared_days: tuple[PublishedSharedDay, ...]


class ReportPublicationService:
    def __init__(self, work: ReportCorrectionWorkService) -> None:
        self.work, self.sources, self.sessions = work, work.sources, work.sessions
        self.reports = WeeklyFromDailyReader(
            UsageWindowReader(self.sessions, clock=self.sources.clock, timeout_ms=10000)
        )

    def preview_in_transaction(
        self, db: Session, actor: ActorContext, choice: ReportCorrectionChoice
    ) -> ReportPublicationPreview:
        """Authorize and validate the exact intended source without writing a command."""
        self.work.require_writer()
        choice = ReportCorrectionChoice.model_validate(choice.model_dump(mode="json"))
        _, original = self.sources.original(db, actor, choice.plan_id, choice.original)
        current = self.sources.current(db, original)
        if (current.reference if current else None) != choice.expected_current:
            raise DomainError("CONFLICT", "The selected report changed; review it again", 409)
        selected, days = self._selected(db, actor, original, current, choice)
        previous = current.shared_days if current else ()
        shared = {d.source.day: d for d in previous}
        if choice.action == "use_shared_candidate":
            assert choice.candidate_fingerprint is not None
            reviewed = SharedWeekCandidateService(self.sources).publication_days(
                db,
                actor,
                choice.plan_id,
                choice.original,
                choice.expected_current or choice.original,
                choice.candidate_fingerprint,
            )
            for day in reviewed:
                prior = shared.get(day.source.day)
                if prior is None or prior.revision_fingerprint != day.revision_fingerprint:
                    shared[day.source.day] = day
        elif choice.action == "use_original_day":
            assert choice.day is not None
            shared.pop(choice.day, None)
        elif choice.action == "use_original_week":
            shared.clear()
        shared_days = tuple(shared[day] for day in sorted(shared))
        if any(d.source not in days for d in shared_days):
            raise DomainError(
                "REPORT_SHARED_DAY_CONFLICT", "Revert shared attribution for this day first", 409
            )
        if selected == (current.selected_days if current else ()) and shared_days == previous:
            raise DomainError("CONFLICT", "These report sources are already selected", 409)
        return ReportPublicationPreview(
            original=original,
            current=current,
            selected_days=selected,
            days=days,
            shared_days=shared_days,
        )

    def assemble_in_transaction(
        self, db: Session, actor: ActorContext, preview: ReportPublicationPreview
    ) -> WeeklyFromDaily:
        report = self.reports.build_in_transaction(
            db, actor, preview.original.report.query, tuple(day.snapshot_id for day in preview.days)
        )
        if report.days != preview.days:
            raise DomainError("CONFLICT", "Saved daily sources differ from this selection", 409)
        return report

    def _selected(
        self,
        db: Session,
        actor: ActorContext,
        original: DailyCoveragePeriodResult,
        current: StoredReportPublication | None,
        choice: ReportCorrectionChoice,
    ) -> tuple[tuple[SelectedReportDay, ...], tuple[WeeklySourceDay, ...]]:
        plan = self.sources.definition(choice.plan_id)
        selected = {value.day: value for value in current.selected_days} if current else {}
        if choice.action == "use_revision":
            assert choice.work_id is not None and choice.day is not None
            work = self.work.inspect_in_transaction(db, actor, choice.work_id)
            if (
                work.state,
                work.request.original,
                work.request.plan_id,
                work.request.day,
                work.verified_fingerprint,
            ) != (
                "ready",
                choice.original,
                choice.plan_id,
                choice.day,
                choice.expected_verified_fingerprint,
            ):
                raise DomainError("CONFLICT", "Select a fully verified preparation", 409)
            selected[choice.day] = SelectedReportDay(
                day=choice.day,
                work_id=choice.work_id,
                revision_id=work.request.revision_id,
                verified_fingerprint=choice.expected_verified_fingerprint,
            )
        elif choice.action == "use_original_day":
            if choice.day not in {day.day for day in original.report.days}:
                raise DomainError("NOT_FOUND", "Reporting day is unavailable", 404)
            selected.pop(choice.day, None)
        elif choice.action == "use_original_week":
            selected.clear()
        ordered = tuple(selected[day] for day in sorted(selected))
        replacements = {}
        for value in ordered:
            verified = CoverageScheduleRepository(db).verified_revision(
                original.id, value.revision_id
            )
            saved_work = ReportCorrectionWorkRepository(db).get(value.work_id)
            if (
                verified is None
                or saved_work is None
                or (
                    verified.fingerprint != value.verified_fingerprint
                    or verified.day != value.day
                    or saved_work.request.revision_id != value.revision_id
                    or saved_work.request.original != choice.original
                    or saved_work.verified_fingerprint != value.verified_fingerprint
                    or saved_work.state != "ready"
                )
            ):
                raise DomainError("CONFLICT", "Selected report verification differs", 409)
            CoverageScheduleService._check_revision(plan, original, verified)
            replacements[value.day] = next(
                day for day in verified.candidate.days if day.day == value.day
            )
        return ordered, tuple(replacements.get(day.day, day) for day in original.report.days)

    def publish_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        choice: ReportCorrectionChoice,
    ) -> dict[str, JsonValue]:
        choice = ReportCorrectionChoice.model_validate(choice.model_dump(mode="json"))
        plan = self.sources.definition(choice.plan_id)
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Report publication actor differs", 403)
        transaction_budget(db, 1000, 3000, 12000)
        with transaction_savepoint(db):
            self.work._execution(db, execution, plan.calendar.scope.id)
            source = UsageArchiveHeadQuery(
                agent_id=plan.configuration.trace.agent_id, node_id=plan.calendar.scope.id
            )
            lock_archive_retirement_in_transaction(db, source)
            self.sources.archive.freeze_head_in_transaction(db, source)
            repo = ReportPublicationRepository(db)
            repo.lock(choice.original.id)
            previous = repo.command(execution.command_id)
            if previous is not None:
                if (previous.request, previous.published_by, previous.namespace) != (
                    choice,
                    principal.user_id,
                    self.sources.namespace,
                ):
                    raise DomainError("CONFLICT", "Publication command differs", 409)
                return self.receipt(previous, created=False)
            preview = self.preview_in_transaction(db, execution, choice)
            current, original = preview.current, preview.original
            selected, days = preview.selected_days, preview.days
            # Only a newly selected day needs current source checks. Existing published
            # days remain immutable even if unrelated late evidence appears later.
            if choice.action == "use_revision":
                day = next(day for day in days if day.day == choice.day)
                status = self.sources.day_source(db, execution, plan, day, freeze_ledger=True)
                if status.changed:
                    raise DomainError(
                        "REPORT_SOURCE_CHANGED", "New evidence arrived; prepare this day again", 409
                    )
            report = self.assemble_in_transaction(db, execution, preview)
            draft = StoredReportPublication.model_construct(
                id=uuid5(execution.command_id, "aris.nova.report-publication"),
                namespace=self.sources.namespace,
                revision=current.revision + 1 if current else 1,
                request=choice,
                definition_fingerprint=plan.fingerprint,
                week=original.week,
                selected_days=selected,
                shared_days=preview.shared_days,
                report=report,
                command_id=execution.command_id,
                published_by=principal.user_id,
                request_id=execution.request_id,
                published_at=self.sources.now(),
                fingerprint="0" * 64,
            )
            value = StoredReportPublication.model_validate(
                {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
            )
            self.work._execution(db, execution, plan.calendar.scope.id)
            if not repo.insert(value):
                raise DomainError("CONFLICT", "Report publication was concurrently recorded", 409)
            self._event(db, execution, value)
            db.flush()
            self.work._execution(db, execution, plan.calendar.scope.id)
            # Ingest and ledger writes share these source/ledger locks. Final read
            # also catches evidence committed before acquiring them.
            if (
                choice.action == "use_revision"
                and self.sources.day_source(db, execution, plan, day, freeze_ledger=True).changed
            ):
                raise DomainError("REPORT_SOURCE_CHANGED", "Reporting evidence changed", 409)
            if self.sources.source_changed is not None:
                self.sources.source_changed(
                    db, plan, original.week, original.fingerprint, "selection"
                )
            return self.receipt(value, created=True)

    @staticmethod
    def receipt(value: StoredReportPublication, *, created: bool) -> dict[str, JsonValue]:
        return {
            "id": str(value.id),
            "fingerprint": value.fingerprint,
            "revision": value.revision,
            "created": created,
            "original_report_id": str(value.request.original.id),
            "usage_ledger_changed": False,
        }

    @staticmethod
    def _event(db: Session, execution: CommandExecution, value: StoredReportPublication) -> None:
        id, action = str(uuid4()), "usage.report_published"
        payload = {
            "publication_id": str(value.id),
            "original_report_id": str(value.request.original.id),
            "fingerprint": value.fingerprint,
            "revision": value.revision,
        }
        db.add(
            DomainEvent(
                event_id=id,
                event_type=action,
                event_version=1,
                aggregate_type="weekly_report",
                aggregate_id=str(value.request.original.id),
                aggregate_version=value.revision,
                occurred_at=value.published_at,
                recorded_at=value.published_at,
                actor=str(execution.actor_id),
                correlation_id=execution.request_id,
                causation_id=str(execution.command_id),
                payload=payload,
            )
        )
        db.flush()
        db.add(OutboxEntry(event_id=id, created_at=value.published_at))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action=action,
                target=str(value.id),
                request_id=execution.request_id,
                recorded_at=value.published_at,
                changes={**payload, "command_id": str(execution.command_id)},
            )
        )
