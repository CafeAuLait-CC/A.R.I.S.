from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.modules.gpu_watches.schemas import GLOBAL, PERMISSION, CancelGpuWatch, CreateGpuWatch
from aris.modules.gpu_watches.service import GpuWatchService


class CreateGpuWatchCommand(DatabaseCommand):
    definition = CommandDefinition(name="gpu_watch.create_own", required_permission=PERMISSION)

    def __init__(self, service: GpuWatchService) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return CreateGpuWatch.model_validate(parameters).model_dump(mode="json")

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
            raise DomainError("PERMISSION_DENIED", "GPU watch actor differs", 403)
        return self.service.create(
            session, execution, CreateGpuWatch.model_validate(parameters)
        ).model_dump(mode="json")


class CancelGpuWatchCommand(CreateGpuWatchCommand):
    definition = CommandDefinition(name="gpu_watch.cancel_own", required_permission=PERMISSION)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return CancelGpuWatch.model_validate(parameters).model_dump(mode="json")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if execution.actor_id != principal.user_id:
            raise DomainError("PERMISSION_DENIED", "GPU watch actor differs", 403)
        return self.service.cancel(
            session, execution, CancelGpuWatch.model_validate(parameters)
        ).model_dump(mode="json")
