"""Own scheduled reads use the original Core confirmation and transaction boundary."""

from typing import Literal

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.plugins.subscription_schemas import (
    PERMISSION,
    CreateReadSubscription,
    RescheduleReadSubscription,
    StopReadSubscription,
)
from aris.plugins.subscription_service import GLOBAL, ReadSubscriptionService


class ReadSubscriptionCommand(DatabaseCommand):
    def __init__(
        self, service: ReadSubscriptionService, operation: Literal["create", "stop", "reschedule"]
    ) -> None:
        if operation not in ("create", "stop", "reschedule"):
            raise ValueError("Choose a fixed scheduled query action")
        self.service, self.operation = service, operation
        self.definition = CommandDefinition(
            name=f"plugin.{operation}_read_subscription", required_permission=PERMISSION
        )

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if self.operation == "reschedule":
            return RescheduleReadSubscription.model_validate(parameters).model_dump(mode="json")
        model = CreateReadSubscription if self.operation == "create" else StopReadSubscription
        return model.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return GLOBAL

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if execution.actor_id != principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Scheduled query owner differs", 403)
        if self.operation == "reschedule":
            return self.service.reschedule_in_transaction(
                session, execution, RescheduleReadSubscription.model_validate(parameters)
            ).model_dump(mode="json")
        value = (
            self.service.create_in_transaction(
                session, execution, CreateReadSubscription.model_validate(parameters)
            )
            if self.operation == "create"
            else self.service.stop_in_transaction(
                session, execution, StopReadSubscription.model_validate(parameters)
            )
        )
        return value.model_dump(mode="json")
