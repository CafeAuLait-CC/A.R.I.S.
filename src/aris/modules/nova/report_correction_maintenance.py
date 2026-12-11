"""Public bounded source inventory for configured report maintenance owners."""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.modules.lyra.weekly_from_daily import WeeklyFromDaily, WeeklySourceDay
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoveragePeriodResult,
    WeeklyEvidenceReview,
    schedule_fingerprint,
)
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import (
    DailyCoverageTarget,
    daily_coverage_targets,
    revision_coverage_target,
)
from aris.modules.nova.report_correction_repo import ReportCorrectionWorkRepository
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import select_report


@dataclass(frozen=True)
class CorrectionDayMaintenance:
    target: DailyCoverageTarget
    source: WeeklySourceDay


@dataclass(frozen=True)
class ReportCorrectionMaintenance:
    original: DailyCoveragePeriodResult
    report: WeeklyFromDaily
    publication: ReportVersionReference | None
    revised_days: frozenset[date]
    active_work_ids: tuple[UUID, ...]
    candidates: tuple[CorrectionDayMaintenance, ...]
    fingerprint: str

    def day_targets(
        self, definition: CoverageScheduleDefinition, original: DailyCoveragePeriodResult
    ) -> tuple[CorrectionDayMaintenance, ...]:
        targets = {
            target.day: target for target in daily_coverage_targets(definition, original.week)
        }
        return (
            *tuple(CorrectionDayMaintenance(targets[day.day], day) for day in original.report.days),
            *self.candidates,
        )


def report_correction_maintenance_in_transaction(
    db: Session,
    definition: CoverageScheduleDefinition,
    original: DailyCoveragePeriodResult,
    *,
    now: datetime,
) -> ReportCorrectionMaintenance:
    """Caller has already checked the explicit schedule's maintenance authority."""
    if (
        original.schedule_id != definition.id
        or original.definition_fingerprint != definition.fingerprint
    ):
        raise DomainError("CONFLICT", "Report correction maintenance method differs", 409)
    selected = select_report(db, original, now=now)
    works = ReportCorrectionWorkRepository(db).for_report(None, original.id)
    candidates: dict[UUID, CorrectionDayMaintenance] = {}
    active = []
    for work in works:
        request = work.request
        if (
            request.definition_fingerprint != definition.fingerprint
            or request.plan_id != definition.id
        ):
            raise DomainError("CONFLICT", "Correction work method differs from this report", 409)
        if work.state in {"pending", "running"}:
            active.append(request.id)
        if work.candidate_fingerprint is not None:
            try:
                source = WeeklySourceDay.model_validate(work.progress["candidate_day"])
            except (ValueError, TypeError, KeyError):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Prepared reporting source is inconsistent", 503
                ) from None
            target = revision_coverage_target(
                definition, original, request.day, request.revision_id
            )
            if source.day != request.day or source.snapshot_id != target.snapshot_id:
                raise DomainError("CONFLICT", "Prepared reporting day binding differs", 409)
            candidates[target.snapshot_id] = CorrectionDayMaintenance(target=target, source=source)
    # CLI-verified revisions predating the portal remain real retained references.
    for verified in CoverageScheduleRepository(db).verified_revisions(original.id):
        CoverageScheduleService._check_revision(definition, original, verified)
        target = revision_coverage_target(definition, original, verified.day, verified.revision_id)
        source = next(day for day in verified.candidate.days if day.day == verified.day)
        value = CorrectionDayMaintenance(target=target, source=source)
        if target.snapshot_id in candidates and candidates[target.snapshot_id] != value:
            raise DomainError("CONFLICT", "Verified and prepared day references differ", 409)
        candidates[target.snapshot_id] = value
    ordered = tuple(candidates[id] for id in sorted(candidates, key=str))
    from aris.core.scheduler.schemas import canonical

    fingerprint = schedule_fingerprint(
        "report_retained_days",
        canonical(
            [
                {
                    "target": value.target.model_dump(mode="json"),
                    "source": value.source.model_dump(mode="json"),
                }
                for value in ordered
            ]
        ),
    )
    return ReportCorrectionMaintenance(
        original=original,
        report=selected.report,
        publication=selected.publication.reference if selected.publication else None,
        revised_days=frozenset(day.day for day in selected.publication.selected_days)
        if selected.publication
        else frozenset(),
        active_work_ids=tuple(active),
        candidates=ordered,
        fingerprint=fingerprint,
    )


def review_week_maintenance_sources(
    schedules: CoverageScheduleService, definition: CoverageScheduleDefinition, week: date
) -> tuple[WeeklyEvidenceReview, ReportCorrectionMaintenance]:
    """Bind the seven daily checks and the selected corrections to the same read snapshot."""
    try:
        with schedules.sessions() as db:
            dialect = db.get_bind().dialect.name
            if dialect == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            elif dialect == "sqlite":
                db.execute(text("BEGIN"))
            transaction_budget(db, 100, 1000, 3000)
            review, original = schedules.evidence_review_in_transaction(db, definition, week)
            transaction_budget(db, 100, 1000, 10000)
            inventory = report_correction_maintenance_in_transaction(
                db, definition, original, now=schedules.clock()
            )
            return review, inventory
    except DBAPIError as error:
        code = database_failure(error)
        raise DomainError(
            code if code == "RETRYABLE_DATABASE_ERROR" else "DEPENDENCY_UNAVAILABLE",
            "Weekly maintenance sources are unavailable",
            503,
        ) from None


def report_correction_maintenance(
    schedules: CoverageScheduleService, definition: CoverageScheduleDefinition, week: date
) -> ReportCorrectionMaintenance:
    _, inventory = review_week_maintenance_sources(schedules, definition, week)
    return inventory
