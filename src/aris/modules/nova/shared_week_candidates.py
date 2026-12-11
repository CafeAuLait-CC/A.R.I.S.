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
from aris.modules.lyra.daily_aggregate_schemas import DailyRollup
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
from aris.modules.nova.published_shared_day import PublishedSharedDay, shared_transfers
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
) -> tuple[SharedWeekProjection, tuple[DailyRollup, ...]]:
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
    return projection, days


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
    if candidate:
        _replay(db, selection, candidate, refs, now)
        retained = set(
            id
            for d in candidate.revisions
            for id in (d.original.snapshot_id, d.selected.snapshot_id)
        )
    else:
        retained = _published_detail_ids(db, selection, refs, now)
    _recheck_current(db, selection, key, now)
    return frozenset(retained)


def _historical_selection(
    db: Session, original: DailyCoveragePeriodResult, candidate: ReviewedSharedWeek, now: datetime
) -> SelectedCoverageReport:
    version = (
        ReportVersionRead(source="original")
        if candidate.selected == candidate.original
        else ReportVersionRead(source="published", reference=candidate.selected)
    )
    return select_report(db, original, now=now, version=version)


def _published_detail_ids(
    db: Session,
    selection: SelectedCoverageReport,
    refs: tuple[SharedDaySealRequest, ...],
    now: datetime,
) -> set[UUID]:
    retained: set[UUID] = set()
    if not selection.publication:
        return retained
    by_candidate = {d.candidate_fingerprint for d in selection.publication.shared_days}
    for fingerprint in sorted(by_candidate):
        candidate = SharedWeekCandidateRepository(db).exact(selection.original.id, fingerprint)
        if candidate is None:
            raise DomainError("CONFLICT", "Published shared candidate is missing", 409)
        historical = _historical_selection(db, selection.original, candidate, now)
        if (
            historical.publication
            and historical.publication.namespace != selection.publication.namespace
        ):
            raise DomainError("CONFLICT", "Published shared candidate namespace differs", 409)
        _replay(db, historical, candidate, refs, now)
        for day in candidate.revisions:
            published = selection.shared_days.get(day.selected.day)
            if not published or published.candidate_fingerprint != fingerprint:
                continue
            if (
                published.source != day.selected
                or published.revision_fingerprint != day.fingerprint
            ):
                raise DomainError("CONFLICT", "Published shared attribution differs", 409)
            current = {
                ref.expected_evidence_fingerprint
                for ref in refs
                if ref.source.snapshot_id == day.original.snapshot_id
            }
            if current == set(day.evidence_fingerprints):
                retained.update((day.original.snapshot_id, day.selected.snapshot_id))
    return retained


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
        projection, _ = self._current(db, actor, plan_id, original, expected_selected)
        return projection

    def publication_days(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        selected: ReportVersionReference,
        expected_fingerprint: str,
    ) -> tuple[PublishedSharedDay, ...]:
        projection, days = self._current(db, actor, plan_id, original, selected)
        if projection.fingerprint != expected_fingerprint:
            raise DomainError("CONFLICT", "Reviewed weekly usage changed", 409)
        return tuple(
            PublishedSharedDay(
                source=day.selected,
                candidate_fingerprint=projection.fingerprint,
                revision_fingerprint=day.revision_fingerprint,
                coverage=day.coverage,
                transfers=shared_transfers(base.buckets[0].durations, day.durations),
            )
            for day, base in zip(projection.days, days, strict=True)
            if day.revision_fingerprint is not None
        )

    def _current_selection(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> SelectedCoverageReport:
        _, period = self.sources.original(db, actor, plan_id, original)
        now = self.sources.now()
        selection = checked_report_selection(period, self.sources.current(db, period), now=now)
        if (selection.id, selection.fingerprint) != (
            expected_selected.id,
            expected_selected.fingerprint,
        ):
            raise DomainError("CONFLICT", "The selected weekly report changed", 409)
        return selection

    def availability_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        selected: ReportVersionReference,
    ) -> tuple[bool, str | None]:
        """Read the next available action without opening day detail or recalculating usage."""
        selection = self._current_selection(db, actor, plan_id, original, selected)
        key, refs = _current_inputs(db, selection)
        repo = SharedWeekCandidateRepository(db)
        candidate = repo.by_source(key) if refs else None
        current = selection.shared_days
        needs_review = False
        publishable = None
        if candidate is not None:
            if any(
                d.selected.day not in current
                or current[d.selected.day].revision_fingerprint != d.fingerprint
                for d in candidate.revisions
            ):
                publishable = candidate.projection_fingerprint
        elif refs:
            selected_seals: set[str] = set()
            for fingerprint in sorted({d.candidate_fingerprint for d in current.values()}):
                previous = repo.exact(original.id, fingerprint)
                if previous is None or previous.original != original:
                    raise DomainError("CONFLICT", "Published shared candidate is missing", 409)
                for revision in previous.revisions:
                    day = current.get(revision.selected.day)
                    if day is not None and day.candidate_fingerprint == fingerprint:
                        if (
                            day.source != revision.selected
                            or day.revision_fingerprint != revision.fingerprint
                        ):
                            raise DomainError(
                                "CONFLICT", "Published shared day differs from its review", 409
                            )
                        selected_seals.update(revision.evidence_fingerprints)
            needs_review = selected_seals != {r.expected_evidence_fingerprint for r in refs}
        _recheck_current(db, selection, key, self.sources.now())
        self.sources.require(db, actor, selection.report.query.node_id)
        return needs_review, publishable

    def available_fingerprint_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> str | None:
        _, fingerprint = self.availability_in_transaction(
            db, actor, plan_id, original, expected_selected
        )
        return fingerprint

    def review_available_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        selected: ReportVersionReference,
    ) -> bool:
        needs_review, _ = self.availability_in_transaction(db, actor, plan_id, original, selected)
        return needs_review

    def _current(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> tuple[SharedWeekProjection, tuple[DailyRollup, ...]]:
        selection = self._current_selection(db, actor, plan_id, original, expected_selected)
        now = self.sources.now()
        key, refs = _current_inputs(db, selection)
        candidate = SharedWeekCandidateRepository(db).by_source(key)
        if not candidate:
            raise DomainError(
                "NOT_FOUND", "There is no reviewed candidate for the current sources", 404
            )
        result = _replay(db, selection, candidate, refs, now)
        _recheck_current(db, selection, key, now)
        self.sources.require(db, actor, selection.report.query.node_id)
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
                    result = self.review_in_transaction(
                        db, actor, plan_id, original, selected, expected_projection_fingerprint
                    )
                    commit_owned_transaction(db)
                    return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Cannot save the weekly candidate", 503
            ) from None

    def review_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        selected: ReportVersionReference,
        expected_projection_fingerprint: str,
    ) -> SharedWeekProjection:
        """Caller owns the write transaction, its timeout and commit."""
        plan, period = self.sources.original(db, actor, plan_id, original)
        ReportPublicationRepository(db).lock(period.id)
        now = self.sources.now()
        selection = checked_report_selection(period, self.sources.current(db, period), now=now)
        if (selected.id, selected.fingerprint) != (selection.id, selection.fingerprint):
            raise DomainError("CONFLICT", "The selected weekly report changed", 409)
        key, refs = _current_inputs(db, selection)
        repo = SharedWeekCandidateRepository(db)
        candidate = repo.by_source(key)
        created = candidate is None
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
            if candidate.source_key != key or result.fingerprint != expected_projection_fingerprint:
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
            result, _ = _replay(db, selection, candidate, refs, now)
        _recheck_current(db, selection, key, self.sources.now())
        self.sources.require(db, actor, plan.calendar.scope.id)
        if created and self.sources.source_changed is not None:
            self.sources.source_changed(db, plan, period.week, period.fingerprint, "shared_review")
        return result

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
        selection = _historical_selection(db, period, candidate, now)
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
        result, _ = _replay(db, selection, candidate, refs, now)
        self.sources.require(db, actor, plan.calendar.scope.id)
        return result
