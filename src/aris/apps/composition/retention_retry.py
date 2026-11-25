"""Confirmed administrator retry; it cannot alter any retention safety decision."""

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.modules.lyra.week_retention_work_schemas import RetentionStatusBinding, RetryWeekRetention
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService

RETENTION_WAKE_CHANNEL = "aris_week_retention"


class RetryRetentionCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="lyra.retry_week_retention", required_permission="identity.manage"
    )

    def __init__(
        self, work: WeekRetentionWorkService, bindings: tuple[RetentionStatusBinding, ...]
    ) -> None:
        self.work = work
        self.bindings = {value.source.node_id: value for value in bindings}
        self.access = AccessService(work.sessions)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return RetryWeekRetention.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        request = RetryWeekRetention.model_validate(parameters)
        binding = self.bindings.get(request.node_id)
        if (
            execution.scope != AccessScope(type="global", id="*")
            or principal.user_id != execution.actor_id
            or binding is None
        ):
            raise DomainError("PERMISSION_DENIED", "Cleanup actor or node differs", 403)
        self.access.require_in_transaction(
            session,
            AccessRequest(
                user_id=principal.user_id,
                permission="usage.read_all",
                scope=AccessScope(type="node", id=request.node_id),
            ),
        )
        current = self.work.retry_in_transaction(session, execution, request)
        if (
            current.request.source != binding.source
            or current.request.plan_id not in binding.plan_ids
        ):
            raise DomainError("CONFLICT", "Cleanup source binding differs", 409)
        notify_database_work(session, RETENTION_WAKE_CHANNEL, str(current.request.plan_id))
        return {
            "state": "ready",
            "node_id": request.node_id,
            "week": str(request.week),
            "work_id": str(request.work_id),
        }
