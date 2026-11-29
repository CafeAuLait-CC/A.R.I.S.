"""Cookie-authenticated read-only calendar editor facts."""

from pydantic import Field, JsonValue, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.nova.maintenance_schemas import MaintenanceCalendarView
from aris.modules.nova.maintenance_service import MaintenanceCalendarService

MAINTENANCE_MEDIA_TYPE = "application/vnd.aris.maintenance-calendar+json"


class MaintenanceRead(AccessContract):
    node_id: str = Field(min_length=1, max_length=128)


class MaintenanceCalendarPortal:
    def __init__(self, login: LoginSessionService, service: MaintenanceCalendarService) -> None:
        if login.namespace != service.namespace or login.sessions is not service.sessions:
            raise ValueError("Maintenance and login must share the workspace")
        self.login, self.service = login, service

    def read(
        self, token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> MaintenanceCalendarView:
        try:
            query = MaintenanceRead.model_validate(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Invalid maintenance node", 422) from None
        current = self.login.current(token)
        actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
        with self.service.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            value = self.service.view_in_transaction(db, actor, query.node_id)
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "Maintenance login changed", 403)
        with self.service.sessions() as db:
            transaction_budget(db, 100, 1000, 2000)
            self.service.require_in_transaction(db, actor, query.node_id)
        return value
