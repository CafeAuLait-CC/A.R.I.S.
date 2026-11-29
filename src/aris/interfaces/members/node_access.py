"""Authenticated read preview for the administrator's selected registered members."""

from uuid import UUID

from pydantic import Field, JsonValue, ValidationError, model_validator

from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.nova.node_access_schemas import NodeReservationAccessView
from aris.modules.nova.node_access_service import NodeReservationAccessService

NODE_ACCESS_MEDIA_TYPE = "application/vnd.aris.node-reservation-access+json"


class NodeAccessInput(AccessContract):
    user_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def distinct_members(self) -> "NodeAccessInput":
        if len(set(self.user_ids)) != len(self.user_ids):
            raise ValueError("Select each registered member once")
        return self


class NodeReservationAccessPortal:
    def __init__(self, login: LoginSessionService, service: NodeReservationAccessService) -> None:
        if (
            login.namespace != service.administration.namespace
            or login.sessions is not service.sessions
        ):
            raise ValueError("Node access requires the same member login workspace")
        self.login, self.service = login, service

    def read(
        self, token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> NodeReservationAccessView:
        try:
            request = NodeAccessInput.model_validate(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Invalid selected members", 422) from None
        current = self.login.current(token)
        with self.service.sessions() as db:
            transaction_budget(db, 100, 1500, 6000)
            actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
            result = self.service.read_in_transaction(db, actor, request.user_ids)
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "Member login changed", 403)
        with self.service.sessions() as db:
            transaction_budget(db, 100, 1000, 2000)
            self.service.directory.require_in_transaction(db, actor.actor_id)
        return result
