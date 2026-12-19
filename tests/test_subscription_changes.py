"""An opt-in notice compares adjacent saved summaries, never the role's raw response."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.schemas import NoticeContent, NotificationDeliveryError
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.interfaces.members.general_hardware import GeneralGpu, GeneralNode
from aris.modules.reminders.recurrence import RecurrenceRule
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_schemas import (
    UNCHANGED,
    SubscriptionDraft,
    SubscriptionQuery,
    SubscriptionRescheduleDraft,
    SubscriptionResultsQuery,
    subscription_notice_id,
    subscription_run_id,
)
from aris.plugins.subscription_summary import same_summary
from tests.test_member_portal_api import login, perform
from tests.test_personal_reminders import CONTEXT
from tests.test_read_subscription_rescheduling import confirmed
from tests.test_read_subscriptions import (
    NodeInput,
    actor,
    count,
    members,
    preview,
    reminders,
    subscriptions,
)

__all__ = ["members", "reminders", "subscriptions"]


def schedule(t, notify="on_change"):
    original = preview(t).request
    draft = SubscriptionDraft(
        id=original.id,
        workflow=original.workflow,
        first_at=original.first_at,
        repeat=original.repeat,
        notify=notify,
    )
    value = t.service.preview(actor(t), draft)
    payload = value.request.model_dump(mode="json")
    if notify == "always":
        assert payload == original.model_dump(mode="json") and "notify" not in payload
    else:
        assert payload["notify"] == notify
    with TestClient(t.app) as client:
        login(client)
        saved = perform(client, t.graph, value.command, payload, "change-" + uuid4().hex)
        assert saved["outcome"]["state"] == "succeeded", saved
    with t.service.sessions() as db:
        row = db.get(ReadSubscriptionRow, str(original.id))
        assert t.service.definition(row).notify == notify
        if notify == "always":
            assert '"notify"' not in row.canonical_request
    return value.request


def tick(t, request, day):
    t.s.clock[0] = request.first_at + timedelta(days=day)
    assert t.service.scheduler.run_once(CONTEXT).state == "completed"


def history(t, request):
    return t.service.read_results(actor(t), SubscriptionResultsQuery(id=request.id)).results


def test_compare_only_generated_timestamp_not_warnings_fields_or_node_state():
    initial = NoticeContent(title="GPU", summary="node-a：未知", context=("查询于 12/14", "部分"))
    current = initial.model_copy(update={"context": ("查询于 12/15", "部分")})
    assert same_summary(initial, current)
    for change in (
        {"summary": "node-a：空闲"},
        {"title": "new"},
        {"context": ("查询于 12/14",)},
        {"context": ("其他", "部分")},
    ):
        assert not same_summary(initial, current.model_copy(update=change))


@pytest.mark.parametrize("mode", ["always", "on_change"])
def test_saved_history_is_independent_of_delivery_and_comparison_survives_restart(
    subscriptions, mode
):
    t = subscriptions
    plan = schedule(t, mode)
    for day in range(3):
        tick(t, plan, day)
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(lambda _: type(t.runs)(t.service).run_once(), range(2)))
        assert result.count("ready") == 1
        delivery = t.dispatcher.run_once()
        if day == 0 or mode == "always":
            assert delivery.state == "delivered"
        else:
            assert delivery is None
    expected = 3 if mode == "always" else 1
    assert count(t, NotificationOutbox) == len(t.transport.sent) == expected
    items = history(t, plan)
    assert len(items) == 3
    assert all(item.content and "未知" in item.content.summary for item in items)
    assert len({item.content.context[0] for item in items}) == 3
    current = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert current.last_result == items[0] and current.notify == mode
    if mode == "on_change":
        assert items[0].reason == items[1].reason == UNCHANGED
        assert items[0].delivery_state is items[1].delivery_state is None
        with t.service.sessions() as db, pytest.raises(DomainError) as refused:
            t.service.delivery_guard(
                db, t.service.actor(db, actor(t)), subscription_notice_id(items[0].run_id)
            )
        assert refused.value.code == "SUBSCRIPTION_UNAVAILABLE"
    assert items[-1].delivery_state == "delivered"
    assert t.runs.next_due_at() is None


def test_change_recovery_reschedule_and_integrity(subscriptions):
    t = subscriptions
    request = schedule(t)
    status = "UNKNOWN"

    def read(_actor, value):
        return GeneralNode(node_id=value.node_id, status=status, telemetry_status="MISSING")

    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("vega.hardware.general", NodeInput, GeneralNode, read),)
    )
    for day, observed in enumerate(["UNKNOWN", "OFFLINE", "OFFLINE", "UNKNOWN"]):
        status = observed
        tick(t, request, day)
        assert t.runs.run_once() == "ready"
        notice = t.dispatcher.run_once()
        if day == 2:
            assert notice is None
        else:
            assert notice.state == "delivered"
    assert len(t.transport.sent) == 3
    items = history(t, request)
    assert items[1].reason == UNCHANGED
    assert "离线" in items[1].content.summary
    row = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    draft = SubscriptionRescheduleDraft(
        previous={"id": row.id, "expected_version": row.version},
        replacement_id=uuid4(),
        first_at=t.s.clock[0] + timedelta(minutes=5),
        repeat=RecurrenceRule(frequency="daily", timezone="UTC"),
    )
    kept = t.service.preview_reschedule(actor(t), draft)
    assert kept.request.replacement.notify == "on_change"
    changed = t.service.preview_reschedule(actor(t), draft.model_copy(update={"notify": "always"}))
    assert changed.request.replacement.notify == "always"
    assert confirmed(t, changed)["state"] == "succeeded"
    assert t.service.read(actor(t), SubscriptionQuery()).subscriptions[0].notify == "always"
    with t.service.sessions.begin() as db:
        db.get(ReadSubscriptionRunRow, str(items[1].run_id)).reason = None
    with pytest.raises(DomainError) as bad:
        history(t, request)
    assert bad.value.code == "SUBSCRIPTION_UNAVAILABLE"


@pytest.mark.parametrize("unknown", [True, False])
def test_uncertain_never_replays_and_definite_failure_allows_next_scheduled_notice(
    subscriptions, unknown
):
    t = subscriptions
    request = schedule(t)
    tick(t, request, 0)
    assert t.runs.run_once() == "ready"
    t.transport.error = NotificationDeliveryError("FIXTURE_FAILURE", outcome_unknown=unknown)
    assert t.dispatcher.run_once().state == ("uncertain" if unknown else "failed")
    t.transport.error = None
    tick(t, request, 1)
    assert t.runs.run_once() == "ready"
    assert count(t, NotificationOutbox) == (1 if unknown else 2)
    assert (history(t, request)[0].reason == UNCHANGED) is unknown
    if unknown:
        assert t.dispatcher.run_once() is None
    else:
        assert t.dispatcher.run_once().state == "delivered"


def test_unchanged_history_retires_without_dropping_uncertain_evidence(subscriptions):
    t = subscriptions
    plan = schedule(t)
    for day in range(35):
        tick(t, plan, day)
        assert t.runs.run_once() == "ready"
        if day == 0:
            t.transport.error = NotificationDeliveryError("FIXTURE_UNKNOWN", outcome_unknown=True)
            assert t.dispatcher.run_once().state == "uncertain"
    assert count(t, NotificationOutbox) == 1
    assert count(t, ReadSubscriptionRunRow) == 33
    with t.service.sessions() as db:
        assert db.get(ReadSubscriptionRunRow, str(subscription_run_id(plan.id, 0))) is not None
        assert db.get(ReadSubscriptionRunRow, str(subscription_run_id(plan.id, 1))) is None
    assert all(item.reason == UNCHANGED for item in history(t, plan))


def test_idle_only_validates_scope_and_keeps_silent_results(subscriptions):
    t = subscriptions
    template = next(
        m for m in t.service.sources.registry.builtins if m.plugin_id == "plugin.aris.own_reminders"
    )
    other = preview(t, manifest=template).request
    with pytest.raises(DomainError):
        t.service.preview(actor(t), other.model_copy(update={"notify": "if_idle"}))
    request = schedule(t, "if_idle")

    def read(_actor, value):
        return GeneralNode(
            node_id=value.node_id,
            status=health,
            telemetry_status=quality,
            observed_at=t.s.clock[0],
            gpus=tuple(
                GeneralGpu(
                    index=index,
                    name="GPU",
                    state=state,
                    memory_used_mib=None,
                    memory_total_mib=None,
                    utilization_percent=None,
                    temperature_c=None,
                )
                for index, state in enumerate(states)
            ),
        )

    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("vega.hardware.general", NodeInput, GeneralNode, read),)
    )
    unknown = "GPU_IDLE_UNKNOWN"
    sent = 0
    for day, sample in enumerate(
        [
            ("OFFLINE", "CURRENT", ["idle"], unknown),
            ("ONLINE", "STALE", ["idle"], unknown),
            ("ONLINE", "CURRENT", [], unknown),
            ("ONLINE", "CURRENT", ["busy", "unknown"], unknown),
            ("ONLINE", "CURRENT", ["busy", "busy"], "ALL_GPUS_BUSY"),
            ("ONLINE", "CURRENT", ["busy", "idle"], None),
            ("ONLINE", "CURRENT", ["busy", "idle"], None),
            ("ONLINE", "CURRENT", ["busy"] * 8 + ["idle"], None),
        ]
    ):
        health, quality, states, reason = sample
        tick(t, request, day)
        assert t.runs.run_once() == "ready"
        item = history(t, request)[0]
        assert item.reason == reason
        notice = t.dispatcher.run_once()
        if reason is None:
            sent += 1
            assert notice.state == "delivered"
            assert f"GPU {states.index('idle')} 空闲" in item.content.title
            assert t.transport.sent[-1].target.external_id == "UADMIN"
        else:
            assert notice is None and item.delivery_state is None
            assert "空闲" not in item.content.summary
        assert len(t.transport.sent) == sent

    row = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    draft = SubscriptionRescheduleDraft(
        previous={"id": row.id, "expected_version": row.version},
        replacement_id=uuid4(),
        first_at=t.s.clock[0] + timedelta(minutes=5),
        repeat=RecurrenceRule(frequency="daily", timezone="UTC"),
    )
    kept = t.service.preview_reschedule(actor(t), draft)
    assert kept.request.replacement.notify == "if_idle"
    assert confirmed(t, kept)["state"] == "succeeded"
    silent = next(item for item in history(t, request) if item.reason == "ALL_GPUS_BUSY")
    with t.service.sessions.begin() as db:
        db.get(ReadSubscriptionRunRow, str(silent.run_id)).reason = None
    with pytest.raises(DomainError) as bad:
        history(t, request)
    assert bad.value.code == "SUBSCRIPTION_UNAVAILABLE"
