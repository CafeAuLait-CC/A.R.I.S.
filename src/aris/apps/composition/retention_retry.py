"""Confirmed administrator retry; it cannot alter any retention safety decision."""

from collections.abc import Callable
from datetime import date, datetime

from pydantic import JsonValue
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.modules.lyra.week_retention_work_schemas import (
    RetentionStatusBinding,
    RetryWeekRetention,
    ReviewChange,
    WeekRetentionRequest,
)
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.report_correction_sources import ReportSourceChange

RETENTION_WAKE_CHANNEL = "aris_week_retention"


def report_retention_wakeup(
    sessions: sessionmaker[Session],
    bindings: tuple[RetentionStatusBinding, ...],
    plans: tuple[CoverageScheduleDefinition, ...],
    clock: Callable[[], datetime] | None,
) -> ReportSourceChange | None:
    scopes = {
        p.id: b.source
        for b in bindings
        if b.automatic_configured
        for p in plans
        if p.id in b.plan_ids
        and (b.source.agent_id, b.source.node_id)
        == (p.configuration.trace.agent_id, p.calendar.scope.id)
    }
    if not scopes:
        return None
    work = WeekRetentionWorkService(sessions, tuple(scopes), enabled=True, clock=clock)

    def wake(
        db: Session,
        plan: CoverageScheduleDefinition,
        week: date,
        original: str,
        change: ReviewChange,
    ) -> None:
        if plan.id not in scopes:
            return
        request = WeekRetentionRequest(
            plan_id=plan.id,
            definition_fingerprint=plan.fingerprint,
            source=scopes[plan.id],
            week=week,
            report_fingerprint=original,
        )
        if work.review_source_changed_in_transaction(db, request, change):
            notify_database_work(db, RETENTION_WAKE_CHANNEL, str(plan.id))

    return wake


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
