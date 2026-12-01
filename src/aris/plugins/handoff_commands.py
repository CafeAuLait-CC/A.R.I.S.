from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.modules.reminders.schemas import GLOBAL, PERMISSION
from aris.plugins.handoff_schemas import ConfirmWorkflowReminder, ConfirmWorkflowReminders
from aris.plugins.reminder_handoffs import WorkflowReminderHandoffs


class CreateWorkflowReminderCommand(DatabaseCommand):
    definition = CommandDefinition(name="plugin.create_reminder", required_permission=PERMISSION)

    def __init__(self, service: WorkflowReminderHandoffs) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ConfirmWorkflowReminder.model_validate(parameters)
        # Signature/shape validation is deterministic. Expiry is checked at actual execution,
        # so an old completed Core request can still return its historical receipt.
        self.service.signer.read(value.token)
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
        ).model_dump(mode="json")


class CreateWorkflowRemindersCommand(DatabaseCommand):
    definition = CommandDefinition(name="plugin.create_reminders", required_permission=PERMISSION)

    def __init__(self, service: WorkflowReminderHandoffs) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ConfirmWorkflowReminders.model_validate(parameters)
        self.service.batch_grants(value)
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
        return self.service.execute_batch(
            session, execution, ConfirmWorkflowReminders.model_validate(parameters)
        ).model_dump(mode="json")
