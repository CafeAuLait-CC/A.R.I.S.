"""Explicitly constructed notification transport; never enabled by Home settings."""

import re
from typing import Any

import httpx

from aris.core.notifications.schemas import (
    NoticeContent,
    NotificationDeliveryError,
    PreparedNotification,
    TransportReceipt,
)
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.message_transport import send_message_payload


def notice_blocks(content: NoticeContent) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": content.title, "emoji": False}},
        {
            "type": "section",
            "text": {"type": "plain_text", "text": content.summary, "emoji": False},
        },
    ]
    if content.fields:
        blocks.append(
            {
                "type": "section",
                "fields": [
                    {"type": "plain_text", "text": f"{item.label}\n{item.value}", "emoji": False}
                    for item in content.fields
                ],
            }
        )
    blocks.extend(
        {"type": "context", "elements": [{"type": "plain_text", "text": line, "emoji": False}]}
        for line in content.context
    )
    return blocks


def message_body(notification: PreparedNotification) -> dict[str, Any]:
    content = notification.content
    return {
        "channel": notification.target.external_id,
        "text": content.fallback(),
        "blocks": notice_blocks(content),
        "mrkdwn": False,
        "parse": "none",
        "link_names": False,
        "unfurl_links": False,
        "unfurl_media": False,
        "metadata": {
            "event_type": "aris_notification",
            "event_payload": {
                "notification_id": str(notification.notification_id),
            },
        },
    }


class SlackNotificationTransport:
    def __init__(
        self, config: SlackSettings, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.config, self.transport = config, transport

    def send(self, notification: PreparedNotification) -> TransportReceipt:
        if not self.config.bot_token.get_secret_value() or not self.config.team_id:
            raise NotificationDeliveryError("SLACK_UNCONFIGURED")
        if (
            notification.target.provider != "slack"
            or notification.target.namespace != self.config.team_id
            or not re.fullmatch(r"[UW][A-Z0-9]{1,127}", notification.target.external_id)
        ):
            raise NotificationDeliveryError("SLACK_RECIPIENT_INVALID")
        return send_message_payload(
            self.config, message_body(notification), transport=self.transport
        )
