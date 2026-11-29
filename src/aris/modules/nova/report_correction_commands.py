from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.modules.nova.report_correction_schemas import (
    CORRECT_REPORTS_PERMISSION,
    CancelReportCorrection,
    PrepareReportCorrection,
    ReportCorrectionChoice,
)
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.report_publication_service import ReportPublicationService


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
