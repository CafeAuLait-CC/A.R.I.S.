import json
from datetime import timedelta
from uuid import uuid5

import httpx
import pytest
from sqlalchemy import delete

from aris.apps.composition.weekly_channel_digest import WeeklyChannelNotifications
from aris.apps.ops.weekly_digest import WeeklyDigestRunner
from aris.core.access.models import RoleBinding
from aris.core.contracts import DomainError
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.schemas import NotificationDeliveryError, TransportReceipt
from aris.core.relay.service import EventRelay
from aris.interfaces.slack.message_transport import (
    send_channel_message_payload,
    send_message_payload,
)
from aris.modules.nova.usage_digest_consumer import WeeklyDigestConsumer
from aris.modules.nova.usage_digest_schemas import _NAMESPACE, EnqueueWeeklyDigest
from aris.modules.nova.usage_digest_service import WeeklyDigestService, WeeklyDigestTemplate
from tests.test_event_relay import LIMITS as RELAY_LIMITS
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_weekly_digest import (
    admin_state,
    derivations,
    digest_state,
    history_state,
    ledger,
    partition_recording,
)

__all__ = [
    "admin_state",
    "derivations",
    "digest_state",
    "history_state",
    "ledger",
    "partition_recording",
]

CHANNEL = "CFIXTURE"


class ChannelFixtureTransport(FixtureTransport):
    def send(self, prepared):
        super().send(prepared)
        assert prepared.target.external_id == CHANNEL
        return TransportReceipt(channel_ref=CHANNEL, message_ref="1731800000.000001")


def channel_service(state):
    service, operator, _, sessions, clock = state
    notes = WeeklyChannelNotifications(
        sessions,
        service.notifications.namespace,
        [WeeklyDigestTemplate(CHANNEL)],
        clock=lambda: clock["now"],
        recipient_user_ids=frozenset({operator.actor_id}),
    )
    notes.channel_id = CHANNEL
    return WeeklyDigestService(notes, service.windows, service.weeks, channel_id=CHANNEL)


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_personal_and_channel_events_deliver_separately_without_replaying(digest_state):
    personal, operator, selection, sessions, clock = digest_state
    channel = channel_service(digest_state)
    consumers = [
        WeeklyDigestConsumer(
            target,
            operator.actor_id,
            recipient,
            mode,
            (selection.node_id,),
            clock["now"] - timedelta(days=30),
            channel_id=channel_id,
        )
        for target, recipient, mode, channel_id in (
            (personal, selection.recipient_user_id, "mine", None),
            (channel, operator.actor_id, "node", CHANNEL),
        )
    ]
    transport = FixtureTransport(sessions)
    channel_transport = ChannelFixtureTransport(sessions)
    runner = WeeklyDigestRunner(
        EventRelay(sessions, consumers, RELAY_LIMITS, clock=lambda: clock["now"]),
        NotificationDispatcher(personal.notifications, LIMITS, transport),
        additional_dispatchers=(
            NotificationDispatcher(channel.notifications, LIMITS, channel_transport),
        ),
    )
    result, due = runner.drain()
    assert result["processed"] == result["delivered"] == 2 and due is None
    assert len(transport.sent) == len(channel_transport.sent) == 1
    assert transport.sent[0].content.title == "Your weekly GPU usage"
    assert channel_transport.sent[0].content.title == "Weekly GPU usage"
    assert transport.sent[0].target.external_id != CHANNEL
    assert transport.sent[0].notification_id != channel_transport.sent[0].notification_id
    assert runner.drain()[0]["delivered"] == 0 and runner.drain()[1] is None


def test_channel_scope_and_legacy_private_id_are_preserved(digest_state):
    personal, operator, selection, _, _ = digest_state
    old = f"weekly:{selection.source}:{selection.id}:{selection.recipient_user_id}:{selection.mode}"
    assert selection.event_id == uuid5(_NAMESPACE, old)
    assert "channel_id" not in selection.model_dump(mode="json")
    channel = channel_service(digest_state)
    selected = selection.model_copy(
        update={
            "mode": "node",
            "recipient_user_id": operator.actor_id,
            "channel_id": CHANNEL,
        }
    )
    summary = channel.preview(operator, selected)
    assert summary.selection.event_id != selection.event_id
    with pytest.raises(DomainError, match="outside this scope"):
        personal.preview(operator, selected)
    with pytest.raises(DomainError, match="outside this scope"):
        channel.preview(operator, selected.model_copy(update={"channel_id": "COTHER"}))
    # Ordinary private delivery cannot claim/consume a channel's outbox record.
    channel.enqueue(
        operator,
        EnqueueWeeklyDigest(
            selection=selected,
            expected_summary_fingerprint=summary.fingerprint,
        ),
    )
    transport = FixtureTransport(personal.sessions)
    assert NotificationDispatcher(personal.notifications, LIMITS, transport).run_once() is None
    assert not transport.sent


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_channel_delivery_rechecks_administrator_access(digest_state):
    _, operator, selection, sessions, _ = digest_state
    service = channel_service(digest_state)
    selected = selection.model_copy(
        update={
            "mode": "node",
            "recipient_user_id": operator.actor_id,
            "channel_id": CHANNEL,
        }
    )
    preview = service.preview(operator, selected)
    service.enqueue(
        operator,
        EnqueueWeeklyDigest(
            selection=selected,
            expected_summary_fingerprint=preview.fingerprint,
        ),
    )
    with sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(operator.actor_id)))
    transport = ChannelFixtureTransport(sessions)
    result = NotificationDispatcher(service.notifications, LIMITS, transport).run_once()
    assert result.state == "failed" and result.code == "PERMISSION_DENIED"
    assert not transport.sent


def test_channel_transport_is_explicit_and_checks_returned_channel():
    from aris.interfaces.slack.config import SlackSettings

    settings = SlackSettings(bot_token="fixture-token", team_id="TFIXTURE")
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "channel": CHANNEL, "ts": "1234.000001"})

    wire = httpx.MockTransport(handler)
    body = {"channel": CHANNEL, "text": "Node total"}
    with pytest.raises(NotificationDeliveryError):
        send_message_payload(settings, body, transport=wire)
    assert not sent
    receipt = send_channel_message_payload(settings, body, expected_channel=CHANNEL, transport=wire)
    assert receipt.channel_ref == CHANNEL and len(sent) == 1
    with pytest.raises(NotificationDeliveryError):
        send_channel_message_payload(settings, body, expected_channel="COTHER", transport=wire)
    assert len(sent) == 1
    with pytest.raises(NotificationDeliveryError) as error:
        send_channel_message_payload(
            settings, {"channel": "COTHER"}, expected_channel="COTHER", transport=wire
        )
    assert error.value.outcome_unknown
