from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.plugins.registry_schemas import (
    ChangeReadWorkflowState,
    RestoreReadWorkflow,
    SaveReadWorkflow,
)
from aris.plugins.registry_service import GLOBAL, ReadWorkflowRegistry


class SaveReadWorkflowCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="plugin.save_read_workflow", required_permission="identity.manage"
    )

    def __init__(self, service: ReadWorkflowRegistry) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return SaveReadWorkflow.model_validate(parameters).model_dump(mode="json")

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
            raise DomainError("PERMISSION_DENIED", "Workflow actor differs", 403)
        return self.service.change(
            session, execution, SaveReadWorkflow.model_validate(parameters)
        ).model_dump(mode="json")


class ChangeReadWorkflowStateCommand(SaveReadWorkflowCommand):
    definition = CommandDefinition(
        name="plugin.change_read_workflow_state", required_permission="identity.manage"
    )

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return ChangeReadWorkflowState.model_validate(parameters).model_dump(mode="json")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Workflow actor differs", 403)
        return self.service.change(
            session, execution, ChangeReadWorkflowState.model_validate(parameters)
        ).model_dump(mode="json")


class RestoreReadWorkflowCommand(SaveReadWorkflowCommand):
    definition = CommandDefinition(
        name="plugin.restore_read_workflow", required_permission="identity.manage"
    )

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return RestoreReadWorkflow.model_validate(parameters).model_dump(mode="json")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Workflow actor differs", 403)
        return self.service.change(
            session, execution, RestoreReadWorkflow.model_validate(parameters)
        ).model_dump(mode="json")
