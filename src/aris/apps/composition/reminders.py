"""Compose a one-shot extension from public scheduler and notification services."""

from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.scheduler.schemas import SchedulerLimits
from aris.core.scheduler.service import SchedulerService, TaskDefinition
from aris.modules.reminders.schemas import PERMISSION
from aris.modules.reminders.service import ReminderService


def build_reminders(
    sessions: sessionmaker[Session],
    namespace: IdentityNamespace,
    users: tuple[str, ...],
    *,
    clock: Callable[[], datetime] | None = None,
) -> ReminderService:
    service = ReminderService(sessions, namespace, users, clock=clock)
    service.scheduler = SchedulerService(
        sessions,
        ((TaskDefinition(kind=service.kind, permission=PERMISSION, scope_type="global"), service),),
        limits=SchedulerLimits(transaction_timeout_ms=5000, lease_seconds=15),
        clock=clock,
    )
    return service
