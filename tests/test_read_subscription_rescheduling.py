"""Owner-confirmed calendar replacement retains history and has one atomic winner."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.core.scheduler.models import ScheduledJobRow
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_schemas import (
    RescheduleReadSubscription,
    SubscriptionQuery,
    SubscriptionRescheduleDraft,
)
from tests.test_member_portal_api import login, post
from tests.test_read_subscriptions import (
    actor,
    count,
    create,
    due,
    members,
    reminders,
    stop,
    subscriptions,
)

__all__ = ["members", "reminders", "subscriptions"]


def preview(state, *, member=False):
    row = state.service.read(actor(state), SubscriptionQuery()).subscriptions[0]
    return state.service.preview_reschedule(
        actor(state, member),
        SubscriptionRescheduleDraft(
            previous={"id": row.id, "expected_version": row.version},
            replacement_id=uuid4(),
            first_at=state.s.clock[0] + timedelta(minutes=10),
            repeat={"frequency": "weekly", "timezone": row.repeat.timezone},
        ),
    )


def confirmed(state, value, key=None):
    with TestClient(state.app) as client:
        login(client)
        key = key or "query-reschedule-" + uuid4().hex
        submitted = post(
            client,
            "/internal/commands",
            {"command": value.command, "parameters": value.request.model_dump(mode="json")},
            key,
        )
        assert submitted.status_code == 202, submitted.text
        pending = submitted.json()["outcome"]
        confirmed = post(
            client,
            "/internal/commands/" + pending["command_id"] + "/confirm",
            {"proof": pending["proof"]},
            key + "-confirm",
        )
        assert confirmed.status_code == 202, confirmed.text
        result = state.graph.worker.run_once()
        if result.state == "failed":
            return {"state": "failed", "code": result.code}
        assert result.state == "succeeded"
        response = client.get("/internal/commands/" + pending["command_id"] + "/review")
        assert response.status_code == 200, response.text
        return response.json()["outcome"]


def test_rescheduling_uses_current_preview_and_core_confirmation_then_only_new_calendar_runs(
    subscriptions,
):
    t = subscriptions
    original = create(t)
    value = preview(t)
    assert count(t, ReadSubscriptionRow) == count(t, ScheduledJobRow) == 1
    with TestClient(t.app) as client:
        login(client)
        response = post(
            client,
            "/internal/members/general",
            {
                "intent": "preview_reschedule_read_subscription",
                "request": {
                    "previous": value.request.previous.model_dump(mode="json"),
                    "replacement_id": str(value.request.replacement.id),
                    "first_at": value.request.replacement.first_at.isoformat(),
                    "repeat": value.request.replacement.repeat.model_dump(mode="json"),
                },
            },
            accept=WORKSPACE_MEDIA_TYPE,
        )
        assert response.status_code == 200, response.json()
        assert response.json()["request"] == value.request.model_dump(mode="json")
        awaiting = post(
            client,
            "/internal/commands",
            {"command": value.command, "parameters": value.request.model_dump(mode="json")},
            "query-unconfirmed-change",
        )
        assert awaiting.status_code == 202 and count(t, ReadSubscriptionRow) == 1
    result = confirmed(t, value, "query-confirmed-change")
    assert result["state"] == "succeeded"
    saved = result["result"]
    assert saved["previous"]["state"] == "stopped"
    assert saved["replacement"]["id"] == str(value.request.replacement.id)
    with TestClient(t.app) as client:
        login(client)
        replay = post(
            client,
            "/internal/commands",
            {"command": value.command, "parameters": value.request.model_dump(mode="json")},
            "query-confirmed-change",
        )
        assert replay.status_code == 200 and replay.json()["outcome"]["duplicate"]
    assert count(t, ReadSubscriptionRow) == count(t, ScheduledJobRow) == 2
    with t.service.sessions() as db:
        assert db.get(ReadSubscriptionRow, str(original.id)).state == "stopped"
    due(t, value.request.replacement)
    assert t.runs.run_once() == "ready"
    assert t.dispatcher.run_once().state == "delivered"
    assert len(t.transport.sent) == 1 and t.transport.sent[0].target.external_id == "UADMIN"


def test_changed_version_source_parameters_owner_and_failed_new_source_leave_old_schedule_intact(
    subscriptions, monkeypatch
):
    t = subscriptions
    original = create(t)
    value = preview(t)
    with pytest.raises(DomainError) as denied:
        preview(t, member=True)
    assert denied.value.code == "NOT_FOUND"
    for replacement in (
        value.request.replacement.model_copy(update={"parameters": {"node_id": "node-b"}}),
        value.request.replacement.model_copy(
            update={"source": value.request.replacement.source.model_copy(update={"revision": 17})}
        ),
        value.request.replacement.model_copy(
            update={
                "repeat": value.request.replacement.repeat.model_copy(
                    update={"timezone": "America/Phoenix"}
                )
            }
        ),
    ):
        altered = value.model_copy(
            update={
                "request": RescheduleReadSubscription(
                    previous=value.request.previous, replacement=replacement
                )
            }
        )
        assert confirmed(t, altered)["code"] == "CONFLICT"
    actual = t.service.sources.prepare

    def unavailable(db, owner, request, *, lock=False):
        if lock:
            assert db.get(ReadSubscriptionRow, str(original.id)).state == "stopped"
            raise DomainError("PLUGIN_CHANGED", "Fixture source changed after stopping", 409)
        return actual(db, owner, request, lock=lock)

    with monkeypatch.context() as patch:
        patch.setattr(t.service.sources, "prepare", unavailable)
        assert confirmed(t, value)["code"] == "PLUGIN_CHANGED"
    assert count(t, ReadSubscriptionRow) == 1
    current = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert current.id == original.id and current.version == 1 and current.state == "active"
    # A due occurrence advances the version and schedules its next day. An old
    # confirmation must roll back even cancellation of that newly queued job.
    due(t, original)
    assert confirmed(t, value)["code"] == "CONFLICT"
    current = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert current.state == "active" and current.next_due_at is not None
    with t.service.sessions() as db:
        tasks = db.scalars(
            select(ScheduledJobRow).where(ScheduledJobRow.scheduled_for == current.next_due_at)
        ).all()
        assert len(tasks) == 1 and tasks[0].state == "pending"


@pytest.mark.parametrize("already_stopped", [False, True])
def test_postgresql_two_rescheduling_confirmations_create_only_one_replacement(
    subscriptions, already_stopped
):
    t = subscriptions
    if t.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires independent PostgreSQL owners and scheduler locks")
    original = create(t)
    if already_stopped:
        stop(t, original)
        # History remains available as an explicit template for a future schedule.
        row = t.service.read(actor(t), SubscriptionQuery(state="history")).subscriptions[0]
        request = SubscriptionRescheduleDraft(
            previous={"id": row.id, "expected_version": row.version},
            replacement_id=uuid4(),
            first_at=t.s.clock[0] + timedelta(minutes=10),
            repeat=row.repeat,
        )
        value = t.service.preview_reschedule(actor(t), request)
    else:
        value = preview(t)
    for index in range(2):
        request = value.request.model_copy(
            update={"replacement": value.request.replacement.model_copy(update={"id": uuid4()})}
        )
        with TestClient(t.app) as client:
            login(client)
            key = "race-reschedule-" + str(index)
            submitted = post(
                client,
                "/internal/commands",
                {"command": value.command, "parameters": request.model_dump(mode="json")},
                key,
            )
            assert submitted.status_code == 202
            pending = submitted.json()["outcome"]
            ready = post(
                client,
                "/internal/commands/" + pending["command_id"] + "/confirm",
                {"proof": pending["proof"]},
                key + "-confirm",
            )
            assert ready.status_code == 202
    barrier = Barrier(2)

    def change(index):
        barrier.wait(timeout=5)
        result = t.graph.worker.run_once()
        return "saved" if result.state == "succeeded" else result.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(change, range(2)))
    assert sorted(results) == ["CONFLICT", "saved"]
    assert count(t, ReadSubscriptionRow) == 2
    assert len(t.service.read(actor(t), SubscriptionQuery()).subscriptions) == 1


def test_old_saved_result_survives_rescheduling_but_its_unsent_notice_is_not_sent(subscriptions):
    t = subscriptions
    original = create(t)
    due(t, original)
    assert t.runs.run_once() == "ready"
    assert count(t, ReadSubscriptionRunRow) == count(t, NotificationOutbox) == 1
    value = preview(t)
    assert confirmed(t, value)["state"] == "succeeded"
    old = t.service.read(actor(t), SubscriptionQuery(state="history")).subscriptions[0]
    assert old.id == original.id and old.last_result.content is not None
    assert old.last_result.state == "ready"
    t.dispatcher.run_once()
    assert len(t.transport.sent) == 0
    assert count(t, ReadSubscriptionRunRow) == 1
