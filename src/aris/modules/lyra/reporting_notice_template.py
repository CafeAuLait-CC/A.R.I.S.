"""English-only bounded factual messages; no inference of a machine power state."""

from datetime import UTC, datetime

from pydantic import JsonValue

from aris.core.notifications.schemas import NoticeContent, NotificationTemplateDefinition
from aris.core.notifications.service import NotificationTemplate
from aris.modules.lyra.reporting_notice_schemas import ReportingNotice


def _time(value: datetime | None) -> str:
    if value is None:
        raise ValueError("A saved reception time is required")
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


class ReportingNoticeTemplate(NotificationTemplate):
    definition = NotificationTemplateDefinition(template_id="lyra.reporting.health", revision="1")

    def render(self, parameters: dict[str, JsonValue]) -> NoticeContent:
        notice = ReportingNotice.model_validate(parameters)
        node = notice.source.node_id
        if notice.kind == "delivery_test":
            return NoticeContent(
                title="ARIS health notification test",
                summary=(
                    f"Test delivery for {node}. No outage is being reported.\n"
                    "Future reception alerts will describe missing reports, not assume that "
                    "the server or its GPU programs have stopped."
                ),
            )
        if notice.kind == "silence":
            return NoticeContent(
                title="ARIS reports interrupted",
                summary=(
                    f"ARIS has not received another report from {node}.\n"
                    f"Last received: {_time(notice.last_received_at)}\n"
                    f"Detected: {_time(notice.occurred_at)}\n"
                    f"Threshold: {notice.threshold_seconds} seconds.\n"
                    "The cause is unknown. This does not establish that the server or its "
                    "GPU programs have stopped."
                ),
            )
        return NoticeContent(
            title="ARIS reports resumed",
            summary=(
                f"ARIS received reports from {node} again.\n"
                f"Previous received: {_time(notice.previous_received_at)}\n"
                f"Reports resumed: {_time(notice.last_received_at)}\n"
                "This confirms report reception only; the interruption cause is unknown."
            ),
        )
