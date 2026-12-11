"""Find and preview original shared use in an authorized published weekly report."""

from datetime import date
from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.shared_day_evidence import SharedDayEvidence
from aris.modules.lyra.shared_day_source_ranges import (
    SharedDaySourceRange,
    locate_day_source_ranges,
)
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_selection import checked_report_selection

__all__ = ["SharedDaySourceLocator", "SharedDaySourceRange"]


class SharedDaySourceLocator:
    def __init__(self, sources: ReportCorrectionSources) -> None:
        self.sources = sources

    def _week(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> tuple[CoverageScheduleDefinition, DailyCoveragePeriodResult]:
        plan, period = self.sources.original(db, actor, plan_id, original)
        current = self.sources.current(db, period)
        selection = checked_report_selection(period, current, now=self.sources.now())
        if (selection.id, selection.fingerprint) != (
            expected_selected.id,
            expected_selected.fingerprint,
        ):
            raise DomainError("CONFLICT", "The selected weekly report changed", 409)
        return plan, period

    def locate_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
        day: date,
    ) -> tuple[SharedDaySourceRange, ...]:
        plan, period = self._week(db, actor, plan_id, original, expected_selected)
        reference = next((d for d in period.report.days if d.day == day), None)
        if reference is None:
            raise DomainError("NOT_FOUND", "The date is not in the original weekly report", 404)
        ranges = locate_day_source_ranges(
            db,
            self.sources.archive,
            reference,
            plan.configuration,
            plan.calendar.timezone,
            self.sources.now(),
        )
        self._week(db, actor, plan_id, original, expected_selected)
        return ranges

    def preview_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
        day: date,
        first_seq: int,
        last_seq: int,
    ) -> SharedDayEvidence:
        ranges = self.locate_in_transaction(db, actor, plan_id, original, expected_selected, day)
        selected = next(
            (
                r
                for r in ranges
                if (r.request.first_seq, r.request.last_seq) == (first_seq, last_seq)
            ),
            None,
        )
        if selected is None:
            raise DomainError("CONFLICT", "The selected original shared source range changed", 409)
        evidence = self.sources.days.shared_evidence_in_transaction(db, actor, selected.request)
        cells = evidence.original_cells
        if (min(c.start_at for c in cells), max(c.end_at for c in cells), len(cells)) != (
            selected.start_at,
            selected.end_at,
            selected.cell_count,
        ):
            raise DomainError(
                "CONFLICT", "Shared evidence differs from its original intervals", 409
            )
        self._week(db, actor, plan_id, original, expected_selected)
        return evidence
