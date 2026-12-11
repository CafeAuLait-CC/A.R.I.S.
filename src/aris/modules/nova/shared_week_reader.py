"""Prepare a weekly shared-use projection from the selected publication and retained seals."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.commands.budgets import database_failure, owned_transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.sealed_report_days import sealed_report_days_in_transaction
from aris.modules.lyra.shared_day_revision import SharedDayRevision
from aris.modules.lyra.shared_day_seal import SharedDaySealService
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_selection import checked_report_selection
from aris.modules.nova.shared_week_projection import SharedWeekProjection, compose_shared_week


class SharedWeekRevisionReader:
    """Read one closed reporting week with the configured correction authority."""

    def __init__(self, sources: ReportCorrectionSources) -> None:
        self.sources = sources
        self.seals = SharedDaySealService(sources.sessions, clock=sources.clock)

    def read(
        self,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> SharedWeekProjection:
        try:
            with self.sources.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                else:
                    db.execute(text("BEGIN"))
                with owned_transaction_budget(db, 1000, 3000, 30000):
                    return self.read_in_transaction(db, actor, plan_id, original, expected_selected)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Historical reporting sources are unavailable", 503
            ) from None

    def read_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> SharedWeekProjection:
        projection, _ = self.review_material_in_transaction(
            db, actor, plan_id, original, expected_selected
        )
        return projection

    def review_material_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        plan_id: UUID,
        original: ReportVersionReference,
        expected_selected: ReportVersionReference,
    ) -> tuple[SharedWeekProjection, tuple[SharedDayRevision, ...]]:
        now = self.sources.now()
        plan, period = self.sources.original(db, actor, plan_id, original)
        publication = self.sources.current(db, period)
        selection = checked_report_selection(period, publication, now=now)
        if (selection.id, selection.fingerprint) != (
            expected_selected.id,
            expected_selected.fingerprint,
        ):
            raise DomainError("CONFLICT", "The selected weekly report changed", 409)
        try:
            days, revisions = sealed_report_days_in_transaction(
                db,
                actor,
                self.seals,
                node_id=plan.calendar.scope.id,
                configuration_fingerprint=plan.configuration.fingerprint,
                original=period.report.days,
                selected=selection.report.days,
                as_of=now,
            )
            result = compose_shared_week(
                selection=selection,
                expected=expected_selected,
                days=days,
                revisions=revisions,
                as_of=now,
            )
        except ValueError:
            raise DomainError(
                "CONFLICT", "Sealed use differs from the selected reporting days", 409
            ) from None
        if self.sources.current(db, period) != publication:
            raise DomainError("CONFLICT", "The selected weekly report changed", 409)
        self.sources.require(db, actor, plan.calendar.scope.id)
        return result, revisions
