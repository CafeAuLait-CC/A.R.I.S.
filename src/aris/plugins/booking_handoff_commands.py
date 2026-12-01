from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.plugins.booking_handoff_schemas import ConfirmWorkflowBooking
from aris.plugins.booking_handoffs import WorkflowBookingHandoffs


class CreateWorkflowBookingCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="plugin.create_reservation", required_permission="reservation.create"
    )

    def __init__(self, service: WorkflowBookingHandoffs) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ConfirmWorkflowBooking.model_validate(parameters)
        # Expiry belongs to execution, preserving the original completed Core receipt.
        self.service.signer.read(value.token)
        return value.model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return self.service.scope(session, ConfirmWorkflowBooking.model_validate(parameters).token)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.service.execute(
            session, execution, principal, ConfirmWorkflowBooking.model_validate(parameters).token
        )
