from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.modules.reminders.schemas import (
    GLOBAL,
    PERMISSION,
    CancelReminder,
    CreateReminder,
    ReplaceReminder,
)
from aris.modules.reminders.service import ReminderService


class CreateReminderCommand(DatabaseCommand):
    definition = CommandDefinition(name="reminder.create_own", required_permission=PERMISSION)

    def __init__(self, service: ReminderService) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return CreateReminder.model_validate(parameters).model_dump(mode="json")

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
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reminder actor differs", 403)
        return self.service.create_in_transaction(
            session, execution, CreateReminder.model_validate(parameters)
        ).model_dump(mode="json")


class CancelReminderCommand(DatabaseCommand):
    definition = CommandDefinition(name="reminder.cancel_own", required_permission=PERMISSION)

    def __init__(self, service: ReminderService) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return CancelReminder.model_validate(parameters).model_dump(mode="json")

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
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reminder actor differs", 403)
        return self.service.cancel_in_transaction(
            session, execution, CancelReminder.model_validate(parameters)
        ).model_dump(mode="json")


class ReplaceReminderCommand(CreateReminderCommand):
    definition = CommandDefinition(name="reminder.replace_own", required_permission=PERMISSION)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return ReplaceReminder.model_validate(parameters).model_dump(mode="json")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reminder actor differs", 403)
        return self.service.replace_in_transaction(
            session, execution, ReplaceReminder.model_validate(parameters)
        ).model_dump(mode="json")
