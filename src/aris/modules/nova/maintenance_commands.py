"""Confirmed calendar publication; the actor and node cannot be supplied as authority."""

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.modules.nova.maintenance_schemas import MAINTENANCE_PERMISSION, PublishMaintenanceCalendar
from aris.modules.nova.maintenance_service import MaintenanceCalendarService


class PublishMaintenanceCalendarCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="maintenance.publish_calendar",
        required_permission=MAINTENANCE_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, service: MaintenanceCalendarService) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = PublishMaintenanceCalendar.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 32768)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(
            type="node", id=PublishMaintenanceCalendar.model_validate(parameters).node_id
        )

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return self.service.publish_in_transaction(
            session, execution, principal, PublishMaintenanceCalendar.model_validate(parameters)
        )
