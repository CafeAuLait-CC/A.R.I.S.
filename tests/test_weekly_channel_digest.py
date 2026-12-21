import json
from datetime import timedelta
from uuid import uuid4, uuid5

import httpx
import pytest
from sqlalchemy import delete, select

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
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.usage_digest_consumer import WeeklyDigestConsumer
from aris.modules.nova.usage_digest_schemas import _NAMESPACE, EnqueueWeeklyDigest
from aris.modules.nova.usage_digest_service import WeeklyDigestService, WeeklyDigestTemplate
from tests.test_event_relay import LIMITS as RELAY_LIMITS
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_weekly_coverage_schedule import CONTEXT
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
    runner, transport, channel_transport = digest_runner(digest_state, ("node-a",))
    result, due = runner.drain()
    assert result["processed"] == result["delivered"] == 2 and due is None
    check_destinations(runner, transport, channel_transport)


def digest_runner(digest_state, nodes, *, after=None):
    personal, operator, selection, sessions, clock = digest_state
    channel = channel_service(digest_state)
    consumers = [
        WeeklyDigestConsumer(
            target,
            operator.actor_id,
            recipient,
            mode,
            nodes,
            after or clock["now"] - timedelta(days=30),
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
    return runner, transport, channel_transport


def check_destinations(runner, transport, channel_transport):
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


def publish_two_nodes(digest_state, delay_second=False):
    service, operator, selection, sessions, clock = digest_state
    schedules = CoverageScheduleService(sessions, enabled=True, clock=lambda: clock["now"])
    with sessions.begin() as db:
        repo = CoverageScheduleRepository(db)
        first = repo.daily_result(selection.id)
        data = repo.get(first.schedule_id).definition.model_dump(mode="json")
        for user in (operator.actor_id, selection.recipient_user_id):
            for role in db.scalars(
                select(RoleBinding.role_id).where(
                    RoleBinding.user_id == str(user),
                    RoleBinding.scope_type == "node",
                    RoleBinding.scope_id == "node-a",
                )
            ):
                db.add(
                    RoleBinding(
                        id=str(uuid4()),
                        user_id=str(user),
                        role_id=role,
                        scope_type="node",
                        scope_id="node-b",
                    )
                )
    data["calendar"]["scope"]["id"] = "node-b"
    data["configuration"]["trace"].update(
        agent_id="agent-b", node_id="node-b", consumer_id="weekly-fixture-node-b"
    )
    plan = CoverageScheduleDefinition.model_validate(data)
    schedules.select(CONTEXT, plan)
    service.weeks = CoverageScheduleReader(
        sessions,
        (plan.id, first.schedule_id),
        include_node_for_personal=True,
        clock=schedules.clock,
    )
    nodes = ("node-b", "node-a")
    if delay_second:
        runner, personal, channel = digest_runner(digest_state, nodes)
        result, due = runner.drain()
        assert result["processed"] == 2 and due is None
        assert not personal.sent and not channel.sent
    # Publish a second fixture with its own calendar, report and committed event.
    clock["now"] += timedelta(minutes=6)
    report = first.report.model_copy(
        update={"query": first.report.query.model_copy(update={"node_id": "node-b"})}
    )
    report = report.model_copy(update={"fingerprint": report.content_fingerprint()})
    second = first.model_copy(
        update={
            "id": uuid5(plan.id, selection.week.isoformat()),
            "event_id": uuid4(),
            "report": report,
            "created_at": clock["now"],
            "schedule_id": plan.id,
            "definition_fingerprint": plan.fingerprint,
        }
    )
    second = second.model_copy(update={"fingerprint": second.content_fingerprint()})
    with sessions.begin() as db:
        repo = CoverageScheduleRepository(db)
        status = repo.get(plan.id)
        schedules._event(db, CONTEXT, status, "daily_report_saved", clock["now"], result=second)
        repo.complete_daily(status, second)
    return nodes


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
@pytest.mark.parametrize("delay_second", [True, False])
def test_one_notification_per_destination_when_two_nodes_finish(digest_state, delay_second):
    nodes = publish_two_nodes(digest_state, delay_second)
    runner, personal, channel = digest_runner(digest_state, nodes)
    result, due = runner.drain()
    assert result["processed"] == (2 if delay_second else 4) and due is None
    assert not result["needs_attention"]
    check_destinations(runner, personal, channel)
    assert [(f.label, f.value) for f in personal.sent[0].content.fields] == [
        ("node-a", "0m"),
        ("node-b", "0m"),
    ]
    assert all(f.value != "0m" for f in channel.sent[0].content.fields)
    assert digest_runner(digest_state, nodes)[0].drain()[0]["delivered"] == 0


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_combined_delivery_rechecks_second_node_read_permission(digest_state):
    _, _, selection, sessions, _ = digest_state
    runner, personal, channel = digest_runner(digest_state, publish_two_nodes(digest_state))
    assert runner.relay.publish_once().deliveries_queued == 4
    for _ in range(4):
        assert runner.relay.run_once().state == "processed"
    with sessions.begin() as db:
        db.execute(
            delete(RoleBinding).where(
                RoleBinding.user_id == str(selection.recipient_user_id),
                RoleBinding.scope_id == "node-b",
            )
        )
    result = runner.dispatcher.run_once()
    assert result.state == "failed" and result.code == "PERMISSION_DENIED"
    assert runner.drain()[0]["delivered"] == 1
    assert not personal.sent and len(channel.sent) == 1


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_late_node_does_not_replay_a_week_across_the_delivery_cutoff(digest_state):
    nodes = publish_two_nodes(digest_state)
    runner, personal, channel = digest_runner(
        digest_state, nodes, after=digest_state[4]["now"] - timedelta(minutes=3)
    )
    result, due = runner.drain()
    assert result["processed"] == 4 and due is None
    assert not personal.sent and not channel.sent
