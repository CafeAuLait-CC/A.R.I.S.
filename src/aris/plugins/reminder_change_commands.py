"""Fixed owner-only reminder commands share original Core confirmation and receipts."""

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.modules.reminders.schemas import GLOBAL, PERMISSION
from aris.plugins.handoff_schemas import ConfirmWorkflowReminder
from aris.plugins.reminder_change_handoffs import WorkflowReminderChangeHandoffs
from aris.plugins.reminder_change_schemas import ReminderChangeOperation


class ChangeWorkflowReminderCommand(DatabaseCommand):
    def __init__(
        self, service: WorkflowReminderChangeHandoffs, operation: ReminderChangeOperation
    ) -> None:
        if operation not in ("cancel", "replace"):
            raise ValueError("Choose one fixed workflow reminder change")
        self.service, self.operation = service, operation
        self.definition = CommandDefinition(
            name="plugin." + operation + "_reminder", required_permission=PERMISSION
        )

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ConfirmWorkflowReminder.model_validate(parameters)
        # Keep expiry/current-source checks at execution, preserving completed Core replay.
        self.service.grant(value.token, self.operation)
        return value.model_dump(mode="json")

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
            raise DomainError("PERMISSION_DENIED", "Workflow reminder actor differs", 403)
        return self.service.execute(
            session,
            execution,
            ConfirmWorkflowReminder.model_validate(parameters).token,
            self.operation,
        ).model_dump(mode="json")
