"""Review a closed week's shared usage and replay its frozen candidate from retained summaries."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.commands.budgets import database_failure, owned_transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.sealed_report_days import (
    report_day_seal_references_in_transaction,
    reviewed_report_rollups_in_transaction,
)
from aris.modules.lyra.shared_day_seal import SharedDaySealRequest
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_selection import (
    ReportVersionRead,
    SelectedCoverageReport,
    checked_report_selection,
    select_report,
)
from aris.modules.nova.shared_week_candidate_repo import (
    ReviewedSharedWeek,
    SharedWeekCandidateRepository,
    candidate_source_key,
)
from aris.modules.nova.shared_week_projection import SharedWeekProjection, compose_shared_week
from aris.modules.nova.shared_week_reader import SharedWeekRevisionReader


def _replay(
    db: Session,
    selection: SelectedCoverageReport,
    candidate: ReviewedSharedWeek,
    refs: tuple[SharedDaySealRequest, ...],
    now: datetime,
) -> SharedWeekProjection:
    if not selection.saved_at <= candidate.reviewed_at <= now:
        raise DomainError("CONFLICT", "Reviewed week predates its selected source", 409)
    days = reviewed_report_rollups_in_transaction(
        db,
        selection.report.query.node_id,
        selection.report.days,
        refs,
        candidate.revisions,
        reviewed_at=candidate.reviewed_at,
    )
    try:
        projection = compose_shared_week(
            selection=selection,
            expected=candidate.selected,
            days=days,
            revisions=candidate.revisions,
            as_of=candidate.reviewed_at,
        )
    except ValueError:
        raise DomainError(
            "CONFLICT", "Reviewed week no longer matches its retained days", 409
        ) from None
    if (
        projection.original != candidate.original
        or projection.fingerprint != candidate.projection_fingerprint
    ):
        raise DomainError("CONFLICT", "Reviewed weekly usage differs from its saved review", 409)
    return projection


def _current_inputs(
    db: Session, selection: SelectedCoverageReport
) -> tuple[str, tuple[SharedDaySealRequest, ...]]:
    period = selection.original
    refs = report_day_seal_references_in_transaction(
        db, selection.report.query.node_id, period.report.days
    )
    key = candidate_source_key(
        ReportVersionReference(id=period.id, fingerprint=period.fingerprint),
        ReportVersionReference(id=selection.id, fingerprint=selection.fingerprint),
        tuple(r.expected_evidence_fingerprint for r in refs),
    )
    return key, refs


def _recheck_current(
    db: Session, selection: SelectedCoverageReport, key: str, now: datetime
) -> None:
    latest = select_report(db, selection.original, now=now)
    if latest != selection or _current_inputs(db, latest)[0] != key:
        raise DomainError("CONFLICT", "Review inputs changed during this read", 409)


def reviewed_shared_detail_ids_in_transaction(
    db: Session,
    definition: CoverageScheduleDefinition,
    original: DailyCoveragePeriodResult,
    *,
    now: datetime,
) -> frozenset[UUID]:
    """Scoped maintenance owner checks all other retention rules and locks before retiring a day."""
    period = CoverageScheduleRepository(db).published_daily_week(definition, original.week)
    if period != original:
        raise DomainError(
            "CONFLICT", "Original reporting week differs from maintenance inputs", 409
        )
    selection = select_report(db, period, now=now)
    key, refs = _current_inputs(db, selection)
    candidate = SharedWeekCandidateRepository(db).by_source(key)
    if not candidate:
        return frozenset()
    _replay(db, selection, candidate, refs, now)
    _recheck_current(db, selection, key, now)
    return frozenset(
        id for d in candidate.revisions for id in (d.original.snapshot_id, d.selected.snapshot_id)
    )


class SharedWeekCandidateService:
    def __init__(self, sources: ReportCorrectionSources) -> None:
        self.sources = sources
        self.reader = SharedWeekRevisionReader(sources)

    def current_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> SharedWeekProjection:
        plan, period = self.sources.original(db, actor, plan_id, original)
        now = self.sources.now()
        selection = checked_report_selection(period, self.sources.current(db, period), now=now)
        if (selection.id, selection.fingerprint) != (
            expected_selected.id,
            expected_selected.fingerprint,
        ):
            raise DomainError("CONFLICT", "The selected weekly report changed", 409)
        key, refs = _current_inputs(db, selection)
        candidate = SharedWeekCandidateRepository(db).by_source(key)
        if not candidate:
            raise DomainError(
                "NOT_FOUND", "There is no reviewed candidate for the current sources", 404
            )
        result = _replay(db, selection, candidate, refs, now)
        _recheck_current(db, selection, key, now)
        self.sources.require(db, actor, plan.calendar.scope.id)
        return result

    def review(
        self,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        selected: ReportVersionReference,
        expected_projection_fingerprint: str,
    ) -> SharedWeekProjection:
        """Verify the displayed projection again and atomically save its audit and revised days."""
        try:
            with self.sources.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                else:
                    db.execute(text("BEGIN IMMEDIATE"))
                with owned_transaction_budget(db, 1000, 3000, 30000):
                    plan, period = self.sources.original(db, actor, plan_id, original)
                    ReportPublicationRepository(db).lock(period.id)
                    now = self.sources.now()
                    selection = checked_report_selection(
                        period, self.sources.current(db, period), now=now
                    )
                    if (selected.id, selected.fingerprint) != (selection.id, selection.fingerprint):
                        raise DomainError("CONFLICT", "The selected weekly report changed", 409)
                    key, refs = _current_inputs(db, selection)
                    repo = SharedWeekCandidateRepository(db)
                    candidate = repo.by_source(key)
                    if candidate is None:
                        result, revisions = self.reader.review_material_in_transaction(
                            db, actor, plan_id, original, selected
                        )
                        candidate = ReviewedSharedWeek(
                            original=original,
                            selected=selected,
                            revisions=revisions,
                            reviewed_by=actor.actor_id,
                            reviewed_at=self.sources.now(),
                            projection_fingerprint=result.fingerprint,
                        )
                        if (
                            candidate.source_key != key
                            or result.fingerprint != expected_projection_fingerprint
                        ):
                            raise DomainError(
                                "CONFLICT", "The reviewed sources or displayed results changed", 409
                            )
                        repo.add(candidate, actor.request_id)
                    else:
                        if candidate.projection_fingerprint != expected_projection_fingerprint:
                            raise DomainError(
                                "CONFLICT",
                                "Displayed week differs from its reviewed candidate",
                                409,
                            )
                        result = _replay(db, selection, candidate, refs, now)
                    _recheck_current(db, selection, key, self.sources.now())
                    self.sources.require(db, actor, plan.calendar.scope.id)
                    commit_owned_transaction(db)
                    return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Cannot save the weekly candidate", 503
            ) from None

    def read_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        fingerprint: str,
    ) -> SharedWeekProjection:
        plan, period = self.sources.original(db, actor, plan_id, original)
        candidate = SharedWeekCandidateRepository(db).exact(period.id, fingerprint)
        if not candidate:
            raise DomainError("NOT_FOUND", "Reviewed weekly candidate does not exist", 404)
        now = self.sources.now()
        version = (
            ReportVersionRead(source="original")
            if candidate.selected == original
            else ReportVersionRead(source="published", reference=candidate.selected)
        )
        selection = select_report(db, period, now=now, version=version)
        if selection.publication and selection.publication.namespace != self.sources.namespace:
            raise DomainError("CONFLICT", "Selected review has another identity namespace", 409)
        refs = report_day_seal_references_in_transaction(
            db,
            plan.calendar.scope.id,
            period.report.days,
            fingerprints=tuple(
                fp for day in candidate.revisions for fp in day.evidence_fingerprints
            ),
        )
        result = _replay(db, selection, candidate, refs, now)
        self.sources.require(db, actor, plan.calendar.scope.id)
        return result
