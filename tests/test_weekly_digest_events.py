from datetime import timedelta
from threading import Event, Thread

import pytest
from sqlalchemy import delete, func, select

from aris.apps.ops.weekly_digest import WeeklyDigestRunner
from aris.core.access.models import RoleBinding
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.models import NotificationOutbox
from aris.core.relay.models import ConsumerInbox
from aris.core.relay.service import EventRelay
from aris.modules.nova.usage_digest_consumer import WeeklyDigestConsumer
from tests.test_event_relay import LIMITS as RELAY_LIMITS
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_weekly_digest import (
    admin_state,
    derivations,
    digest_state,
    history_state,
    ledger,
    partition_recording,
    reviewed,
)

__all__ = [
    "admin_state",
    "derivations",
    "digest_state",
    "history_state",
    "ledger",
    "partition_recording",
]


def graph(state, *, after=None):
    service, operator, selection, sessions, clock = state
    consumer = WeeklyDigestConsumer(
        service,
        operator.actor_id,
        selection.recipient_user_id,
        "mine",
        (selection.node_id,),
        after if after is not None else clock["now"] - timedelta(days=30),
    )
    relay = EventRelay(sessions, [consumer], RELAY_LIMITS, clock=lambda: clock["now"])
    transport = FixtureTransport(sessions)
    dispatcher = NotificationDispatcher(service.notifications, LIMITS, transport)
    return consumer, relay, transport, dispatcher


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_committed_week_event_delivers_once_and_finishes_without_polling(digest_state):
    service, operator, selection, sessions, _ = digest_state
    _, relay, transport, dispatcher = graph(digest_state)
    runner = WeeklyDigestRunner(relay, dispatcher)
    result, due = runner.drain()
    assert result["published"] == result["processed"] == result["delivered"] == 1
    assert due is None and not result["needs_attention"]
    assert len(transport.sent) == 1 and transport.sent[0].content.title == "Your weekly GPU usage"
    assert "node-a · 0m recorded" in transport.sent[0].content.fallback()
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(ConsumerInbox)) == 1
    assert service.enqueue(operator, reviewed(digest_state)).duplicate
    assert runner.drain()[1] is None and len(transport.sent) == 1
    assert relay.next_due_at() is None and dispatcher.next_due_at() is None


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_automatic_delivery_cutoff_does_not_replay_old_reports(digest_state):
    *_, clock = digest_state
    _, relay, transport, dispatcher = graph(digest_state, after=clock["now"] + timedelta(seconds=1))
    result, due = WeeklyDigestRunner(relay, dispatcher).drain()
    assert result["processed"] == 1 and result["delivered"] == 0
    assert due is None and not transport.sent


@pytest.mark.parametrize("digest_state", ["daily_rollups"], indirect=True)
def test_crash_before_relay_commit_recovers_the_same_intent_after_lease(digest_state, monkeypatch):
    service, _, _, sessions, clock = digest_state
    _, relay, transport, dispatcher = graph(digest_state)
    assert relay.publish_once().deliveries_queued == 1
    claim = relay.claim()
    original = service.notifications.enqueue

    class Interrupted(BaseException):
        pass

    def interrupted(db, intent):
        original(db, intent)
        raise Interrupted()

    with monkeypatch.context() as patch:
        patch.setattr(service.notifications, "enqueue", interrupted)
        with pytest.raises(Interrupted):
            relay.execute(claim)
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(NotificationOutbox)) == 0
        assert db.scalar(select(func.count()).select_from(ConsumerInbox)) == 0
    assert relay.next_due_at() == claim.lease_expires_at
    clock["now"] = claim.lease_expires_at + timedelta(seconds=1)
    result, due = WeeklyDigestRunner(relay, dispatcher).drain()
    assert result["processed"] == result["delivered"] == 1 and due is None
    assert len(transport.sent) == 1


def test_read_permission_is_rechecked_before_a_saved_digest_is_sent(digest_state):
    service, operator, selection, sessions, _ = digest_state
    service.enqueue(operator, reviewed(digest_state))
    _, _, transport, dispatcher = graph(digest_state)
    assert dispatcher.next_due_at() == service.notifications.now()
    with sessions.begin() as db:
        db.execute(
            delete(RoleBinding).where(RoleBinding.user_id == str(selection.recipient_user_id))
        )
    result = dispatcher.run_once()
    assert result.state == "failed" and result.code == "PERMISSION_DENIED"
    assert not transport.sent and dispatcher.next_due_at() is None


def test_digest_runner_waits_for_events_and_only_pending_retry_deadlines(monkeypatch):
    from datetime import UTC, datetime

    from aris.apps.ops.weekly_digest import WeeklyDigestRunner

    class Dispatcher:
        service = type("Service", (), {"now": staticmethod(lambda: now)})()

    now = datetime(2026, 11, 25, tzinfo=UTC)
    runner = WeeklyDigestRunner(None, Dispatcher())
    stopped, first, second = Event(), Event(), Event()
    calls = []

    def drain():
        calls.append(now)
        (first if len(calls) == 1 else second).set()
        return {"state": "idle"}, None

    monkeypatch.setattr(runner, "drain", drain)
    worker = Thread(target=runner.run, args=(stopped.is_set, lambda _: None))
    worker.start()
    try:
        assert first.wait(1)
        assert not second.wait(0.03) and len(calls) == 1
        runner.notify()
        assert second.wait(1) and len(calls) == 2
    finally:
        stopped.set()
        runner.notify()
        worker.join(1)
        assert not worker.is_alive()

    waits = []

    class ClockWait(Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            stopped.set()

    stopped.clear()
    runner.wakeup = ClockWait()
    monkeypatch.setattr(runner, "drain", lambda: ({"state": "retry"}, now + timedelta(seconds=37)))
    runner.run(stopped.is_set, lambda _: None)
    assert waits == [37.0]
