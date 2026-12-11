from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.modules.nova.report_correction_schemas import (
    CORRECT_REPORTS_PERMISSION,
    CancelReportCorrection,
    PrepareReportCorrection,
    ReportCorrectionChoice,
    ReviewSharedWeek,
)
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.report_publication_service import ReportPublicationService
from aris.modules.nova.shared_week_candidates import SharedWeekCandidateService


class ReviewSharedWeekCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="usage.review_shared_week",
        required_permission=CORRECT_REPORTS_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, work: ReportCorrectionWorkService) -> None:
        work.require_writer()
        self.work = work
        self.candidates = SharedWeekCandidateService(work.sources)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ReviewSharedWeek.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 8192)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        plan = self.work.sources.definition(ReviewSharedWeek.model_validate(parameters).plan_id)
        return AccessScope(type="node", id=plan.calendar.scope.id)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        query = ReviewSharedWeek.model_validate(parameters)
        node = self.work.sources.definition(query.plan_id).calendar.scope.id
        if execution.actor_id != principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Report review actor differs", 403)
        transaction_budget(session, 1000, 3000, 30000)
        with transaction_savepoint(session):
            self.work._execution(session, execution, node)
            result = self.candidates.review_in_transaction(
                session,
                execution,
                query.plan_id,
                query.original,
                query.selected,
                query.expected_projection_fingerprint,
            )
            self.work._execution(session, execution, node)
            return {
                "original_report_id": str(result.original.id),
                "projection_fingerprint": result.fingerprint,
                "reviewed_days": sum(day.revision_fingerprint is not None for day in result.days),
                "published": False,
            }


class PrepareReportCorrectionCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="usage.prepare_report_correction",
        required_permission=CORRECT_REPORTS_PERMISSION,
        requires_confirmation=False,
    )

    def __init__(self, service: ReportCorrectionWorkService) -> None:
        service.require_writer()
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = PrepareReportCorrection.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 8192)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        plan = self.service.sources.definition(
            PrepareReportCorrection.model_validate(parameters).plan_id
        )
        return AccessScope(type="node", id=plan.calendar.scope.id)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.service.prepare_in_transaction(
            session, execution, principal, PrepareReportCorrection.model_validate(parameters)
        )


class PublishReportCorrectionCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="usage.publish_report_correction",
        required_permission=CORRECT_REPORTS_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, service: ReportPublicationService) -> None:
        service.work.require_writer()
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ReportCorrectionChoice.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 8192)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        plan = self.service.sources.definition(
            ReportCorrectionChoice.model_validate(parameters).plan_id
        )
        return AccessScope(type="node", id=plan.calendar.scope.id)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.service.publish_in_transaction(
            session, execution, principal, ReportCorrectionChoice.model_validate(parameters)
        )


class CancelReportCorrectionCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="usage.cancel_report_correction",
        required_permission=CORRECT_REPORTS_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, service: ReportCorrectionWorkService) -> None:
        service.require_writer()
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = CancelReportCorrection.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 8192)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        plan = self.service.sources.definition(
            CancelReportCorrection.model_validate(parameters).plan_id
        )
        return AccessScope(type="node", id=plan.calendar.scope.id)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.service.cancel_in_transaction(
            session, execution, principal, CancelReportCorrection.model_validate(parameters)
        )
