"""One confirmed all-or-nothing administrator choice of reservation node membership."""

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.modules.nova.node_access_schemas import ManageNodeReservationAccess
from aris.modules.nova.node_access_service import NodeReservationAccessService


class ManageNodeReservationAccessCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="identity.manage_node_reservations",
        required_permission="identity.manage",
        requires_confirmation=True,
    )

    def __init__(self, service: NodeReservationAccessService) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ManageNodeReservationAccess.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 8192)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.service.manage_in_transaction(
            session, execution, principal, ManageNodeReservationAccess.model_validate(parameters)
        )
