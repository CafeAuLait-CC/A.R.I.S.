"""Explicit channel route with a real administrator as its authorization principal."""

import re

from sqlalchemy.orm import Session

from aris.core.access.schemas import ExternalSubject
from aris.core.notifications.schemas import (
    NotificationDeliveryError,
    PreparedNotification,
    TransportReceipt,
)
from aris.core.notifications.service import NotificationService
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.message_transport import send_channel_message_payload
from aris.interfaces.slack.notifications import message_body


class WeeklyChannelNotifications(NotificationService):
    """No channel is registered as a user or substituted into the identity directory."""

    channel_id: str

    def target(self, session: Session, recipient_user_id: str) -> ExternalSubject:
        principal = super().target(session, recipient_user_id)
        return ExternalSubject(
            provider=principal.provider,
            namespace=principal.namespace,
            external_id=self.channel_id,
        )


class WeeklyChannelTransport:
    def __init__(self, settings: SlackSettings, channel_id: str) -> None:
        if not re.fullmatch(r"[CG][A-Z0-9]{1,127}", channel_id):
            raise ValueError("Weekly channel requires an explicit Slack channel")
        self.settings, self.channel_id = settings, channel_id

    def send(self, notification: PreparedNotification) -> TransportReceipt:
        target = notification.target
        if (
            target.provider != "slack"
            or target.namespace != self.settings.team_id
            or target.external_id != self.channel_id
        ):
            raise NotificationDeliveryError("SLACK_RECIPIENT_INVALID")
        return send_channel_message_payload(
            self.settings, message_body(notification), expected_channel=self.channel_id
        )
