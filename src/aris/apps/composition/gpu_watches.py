from aris.apps.worker.gpu_watches import GpuWatchRuntime
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.schemas import NotificationLimits
from aris.interfaces.members.gpu_watches import GpuWatchPortal
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.notifications import SlackNotificationTransport


def build_gpu_watch_runtime(
    portal: GpuWatchPortal | None, slack: SlackSettings, database_url: str
) -> GpuWatchRuntime | None:
    if portal is None:
        return None
    if not slack.configured:
        raise ValueError("GPU watches require configured Slack delivery")
    runtime = GpuWatchRuntime(
        portal.service,
        NotificationDispatcher(
            portal.service.notifications,
            NotificationLimits(
                lock_timeout_ms=100,
                statement_timeout_ms=1000,
                transaction_timeout_ms=3000,
                lease_seconds=15,
                max_attempts=3,
                retry_base_seconds=5,
            ),
            SlackNotificationTransport(slack),
        ),
        database_url,
    )
    portal.delivery_state = lambda: runtime.state
    portal.service.runtime_available = lambda: (
        runtime.state not in {"not_started", "failed", "stopped"}
    )
    return runtime
