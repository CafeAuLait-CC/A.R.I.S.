"""Optional bounded reception delivery, sharing the health worker's existing wakeups."""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.schemas import NotificationHandle, NotificationLimits
from aris.core.notifications.service import NotificationService
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.notifications import SlackNotificationTransport
from aris.modules.lyra.reporting_gap_history_schemas import ReportingGapScan
from aris.modules.lyra.reporting_gap_history_service import ReportingGapHistoryService
from aris.modules.lyra.reporting_notice_service import ReportingNoticeService
from aris.modules.lyra.reporting_notice_template import ReportingNoticeTemplate
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class ReportingNoticeConfig(AccessContract):
    enabled: bool = Field(default=False, strict=True)
    namespace: IdentityNamespace
    operator_user_id: UUID
    recipient_user_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)
    automatic_after: AwareDatetime
    slack_settings: Path
    notification_limits: NotificationLimits

    @model_validator(mode="after")
    def fixed_delivery_scope(self) -> "ReportingNoticeConfig":
        if self.namespace.provider != "slack" or len(set(self.recipient_user_ids)) != len(
            self.recipient_user_ids
        ):
            raise ValueError("Reception notices require unique explicit Slack recipients")
        return self


class ReportingNoticeRunner:
    def __init__(self, service: ReportingNoticeService, dispatcher: NotificationDispatcher) -> None:
        if dispatcher.service is not service.notifications:
            raise ValueError("Reception delivery must use the same scoped registry")
        self.service, self.dispatcher = service, dispatcher
        self.clock = service.notifications.now
        self.next_due_at = dispatcher.next_due_at()
        self.pending = False
        self.observed: dict[UsageArchiveHeadQuery, bool] = {}

    def capture(self, status: ReportingGapScan) -> int:
        if status.state != "caught_up":
            return 0
        source = status.source
        if self.observed.get(source) == status.received_silence and not status.saved:
            return 0
        handles = self.service.capture(source)
        self.observed[source] = status.received_silence
        return self.queue(handles)

    def queue(self, handles: tuple[NotificationHandle, ...]) -> int:
        self.pending |= any(handle.state in {"queued", "running"} for handle in handles)
        return sum(not handle.duplicate for handle in handles)

    def dispatch_due(self, stopping: Callable[[], bool] = lambda: False) -> dict[str, int] | None:
        if not self.pending and (self.next_due_at is None or self.next_due_at > self.clock()):
            return None
        self.pending = False
        counters = {"delivered": 0, "retry": 0, "suppressed": 0, "needs_attention": 0}
        try:
            for _ in range(8):
                if stopping():
                    break
                result = self.dispatcher.run_once()
                if result is None:
                    break
                if result.state == "delivered":
                    counters["delivered"] += 1
                elif result.state == "retry":
                    counters["retry"] += 1
                elif result.state == "failed" and result.code == "RECEPTION_ALREADY_CHANGED":
                    counters["suppressed"] += 1
                else:
                    counters["needs_attention"] += 1
            else:
                self.pending = True
            self.next_due_at = self.dispatcher.next_due_at()
        except DomainError:
            self.next_due_at = self.clock() + timedelta(seconds=60)
            self.pending = False
            raise
        return counters


def build_reporting_notice_runner(
    history: ReportingGapHistoryService,
    config: ReportingNoticeConfig,
    *,
    sources: tuple[UsageArchiveHeadQuery, ...],
    slack: SlackSettings,
) -> ReportingNoticeRunner | None:
    if not config.enabled:
        return None
    if not slack.configured or slack.team_id != config.namespace.namespace:
        raise ValueError("Reception delivery workspace differs from Slack configuration")
    notifications = NotificationService(
        history.sessions,
        config.namespace,
        [ReportingNoticeTemplate()],
        clock=history.clock,
        recipient_user_ids=frozenset(config.recipient_user_ids),
    )
    service = ReportingNoticeService(
        history,
        notifications,
        operator_id=config.operator_user_id,
        sources=sources,
        automatic_after=config.automatic_after,
    )
    return ReportingNoticeRunner(
        service,
        NotificationDispatcher(
            notifications, config.notification_limits, SlackNotificationTransport(slack)
        ),
    )
