"""Cookie and current-permission boundary for administrator reservation reads."""

from pydantic import JsonValue, ValidationError

from aris.core.access.sessions import LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.nova.reservation_admin_queries import AdministrativeReservationQueries
from aris.modules.nova.reservation_admin_schemas import (
    AdministrativeReservationPage,
    AdministrativeReservationQuery,
)

ADMIN_RESERVATIONS_MEDIA_TYPE = "application/vnd.aris.administrative-reservations+json"


class AdministrativeReservationPortal:
    def __init__(
        self, login: LoginSessionService, queries: AdministrativeReservationQueries
    ) -> None:
        if login.sessions is not queries.sessions or login.namespace != queries.boundary.namespace:
            raise ValueError("Reservation administration must share the member workspace")
        self.login, self.queries = login, queries

    def read(
        self, token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> AdministrativeReservationPage:
        try:
            query = AdministrativeReservationQuery.model_validate(payload)
        except ValidationError:
            raise DomainError(
                "VALIDATION_ERROR", "Invalid reservation administration parameters", 422
            ) from None
        current = self.login.current(token)
        actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
        with self.queries.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            value = self.queries.page_in_transaction(db, actor, query)
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reservation login changed", 403)
        with self.queries.sessions() as db:
            transaction_budget(db, 100, 1000, 2000)
            self.queries.require_reader(db, actor, query.node_id)
        return value
