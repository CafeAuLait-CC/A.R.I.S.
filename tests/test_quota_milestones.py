"""Personal, opt-in, bounded quota notices through the original approval and dispatch path."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.schemas import NotificationDeliveryError
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.modules.nova.own_policy_usage import OwnPolicyUsage
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_schemas import LimitedQuota
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_units import PolicyTimeWindow
from aris.modules.nova.recorded_quota_balance import RecordedQuotaBalance
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_schemas import (
    SubscriptionDraft,
    subscription_notice_id,
    subscription_run_id,
)
from tests.test_member_portal_api import login, perform
from tests.test_read_subscriptions import (
    NodeInput,
    actor,
    count,
    members,
    preview,
    reminders,
    subscriptions,
)
from tests.test_subscription_changes import history, tick

__all__ = ["members", "reminders", "subscriptions"]


def evidence(t, case, node):
    def seconds(n):
        return ExactGpuSeconds(numerator=n, denominator=1000)

    total = 360000
    start = case.start
    owner = case.owner
    balance = RecordedQuotaBalance.model_construct(
        owner_id=owner,
        node_id=node,
        limit_gpu_seconds=total,
        minimum_used_gpu_seconds=seconds(case.used),
        remaining_upper_bound_gpu_seconds=seconds(max(0, total * 1000 - case.used)),
        verified_short_gaps_included=False,
        model_weight_basis="recorded_models",
        residency_evidence_fingerprint="a" * 64,
        fingerprint="0" * 64,
    )
    balance = balance.model_copy(update={"fingerprint": balance.content_fingerprint()})
    quota = OwnPolicyUsage.model_construct(
        owner_id=owner,
        node_id=node,
        source_name="fixture",
        source_version=1,
        selection_revision=1,
        assessed_at=t.s.clock[0],
        period=PolicyTimeWindow(start_at=start, end_at=start + timedelta(days=7)),
        mode="enforced",
        assessment_scope="own_formal_policy_usage",
        limit=LimitedQuota(kind="limited", gpu_seconds=total),
        state="recorded_limit_reached" if case.used >= total * 1000 else "recorded_below_limit",
        recorded_weighted_gpu_seconds=seconds(case.used),
        recorded_balance=balance if case.assessed else None,
        fingerprint="0" * 64,
    )
    return OwnPolicyUsage.model_validate(
        {
            **quota.model_dump(mode="json"),
            "fingerprint": approval_fingerprint(
                "own_selected_policy_usage", quota, exclude={"fingerprint"}
            ),
        }
    )


def schedule(t):
    case = SimpleNamespace(start=t.s.clock[0], owner=t.s.admin, used=288000000, assessed=True)

    def quota(_actor, query):
        return evidence(t, case, query.node_id)

    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("nova.quota.mine", NodeInput, OwnPolicyUsage, quota),)
    )
    source = next(
        m for m in t.service.sources.registry.builtins if m.plugin_id == "plugin.aris.own_quota"
    )
    base = preview(t, manifest=source).request
    value = t.service.preview(
        actor(t),
        SubscriptionDraft(
            id=base.id,
            workflow=base.workflow,
            first_at=base.first_at,
            repeat=base.repeat,
            notify="quota_milestones",
        ),
    )
    assert count(t, ReadSubscriptionRow) == 0
    with TestClient(t.app) as client:
        login(client)
        saved = perform(
            client,
            t.graph,
            value.command,
            value.request.model_dump(mode="json"),
            "milestones-" + uuid4().hex,
        )
        assert saved["outcome"]["state"] == "succeeded", saved
    return case, value.request


def test_quota_mode_cannot_target_other_queries(subscriptions):
    t = subscriptions
    base = preview(t).request
    with pytest.raises(DomainError) as error:
        t.service.preview(
            actor(t),
            SubscriptionDraft(
                id=base.id,
                workflow=base.workflow,
                first_at=base.first_at,
                repeat=base.repeat,
                notify="quota_milestones",
            ),
        )
    assert error.value.status == 422
    assert count(t, ReadSubscriptionRow) == 0


def test_exact_threshold_previous_pending_notices_week_change_and_reset(subscriptions):
    t = subscriptions
    case, plan = schedule(t)
    for day, (amount, reason, notices) in enumerate(
        [
            (287999999, "QUOTA_BELOW", 0),
            (288000000, None, 1),
            (288000001, "QUOTA_ALREADY_NOTIFIED", 1),
            (359999999, "QUOTA_UNAVAILABLE", 1),
            (359999999, "QUOTA_ALREADY_NOTIFIED", 1),
            (360000000, None, 2),
            (360000001, "QUOTA_ALREADY_NOTIFIED", 2),
            (360000001, None, 3),
        ]
    ):
        if day == 7:
            case.start += timedelta(days=7)
        case.assessed = day != 3
        case.used = amount
        tick(t, plan, day)
        if day == 1:
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: type(t.runs)(t.service).run_once(), range(2)))
            assert results.count("ready") == 1
        else:
            assert type(t.runs)(t.service).run_once() == "ready"
        saved = history(t, plan)[0]
        assert saved.content and saved.reason == reason
        assert count(t, NotificationOutbox) == notices
        if reason:
            assert saved.delivery_state is None
            with t.service.sessions() as db, pytest.raises(DomainError):
                t.service.delivery_guard(db, t.s.admin, subscription_notice_id(saved.run_id))
        else:
            assert ("100%" if day >= 5 else "80%") in saved.content.title
    assert len(history(t, plan)) == 8


def test_invalid_quota_evidence_and_foreign_owner_do_not_notify(subscriptions):
    t = subscriptions
    case, plan = schedule(t)
    tick(t, plan, 0)
    case.assessed = False
    assert t.runs.run_once() == "ready"
    assert history(t, plan)[0].reason == "QUOTA_UNAVAILABLE"
    with t.service.sessions() as db:
        parent = db.get(ReadSubscriptionRow, str(plan.id))
        row = db.get(ReadSubscriptionRunRow, str(subscription_run_id(plan.id, 0)))
        row.reason = None
        with pytest.raises(DomainError):
            t.service.result(row, parent)
    case.assessed = True
    case.owner = uuid4()
    tick(t, plan, 1)
    assert t.runs.run_once() != "ready"
    assert count(t, NotificationOutbox) == 0


@pytest.mark.parametrize("unknown", [True, False])
def test_quota_notice_waits_for_next_read_on_failure_and_never_replays_uncertain(
    subscriptions, unknown
):
    t = subscriptions
    case, plan = schedule(t)
    tick(t, plan, 0)
    assert t.runs.run_once() == "ready"
    t.transport.error = NotificationDeliveryError("FIXTURE_FAILURE", outcome_unknown=unknown)
    assert t.dispatcher.run_once().state == ("uncertain" if unknown else "failed")
    t.transport.error = None
    tick(t, plan, 1)
    assert t.runs.run_once() == "ready"
    assert (history(t, plan)[0].reason == "QUOTA_ALREADY_NOTIFIED") is unknown
    if unknown:
        assert t.dispatcher.run_once() is None
    else:
        assert t.dispatcher.run_once().state == "delivered"
    case.used = 360000000
    tick(t, plan, 2)
    assert t.runs.run_once() == "ready"
    assert t.dispatcher.run_once().state == "delivered"
    case.used = 300000000
    tick(t, plan, 3)
    assert t.runs.run_once() == "ready"
    assert t.dispatcher.run_once() is None


def test_previous_week_not_delivered_after_rollover(subscriptions):
    t = subscriptions
    case, plan = schedule(t)
    case.start -= timedelta(days=6, hours=23)
    tick(t, plan, 0)
    assert t.runs.run_once() == "ready"
    event = subscription_notice_id(history(t, plan)[0].run_id)
    with t.service.sessions() as db:
        t.service.delivery_guard(db, t.s.admin, event)
    t.s.clock[0] += timedelta(hours=1)
    with t.service.sessions() as db, pytest.raises(DomainError) as error:
        t.service.delivery_guard(db, t.s.admin, event)
    assert "week" in str(error.value).lower()
