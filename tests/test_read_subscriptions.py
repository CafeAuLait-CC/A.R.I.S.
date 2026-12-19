"""Confirmed scheduled reads, durable lease recovery and current-authority delivery."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from aris.core.access.admin_schemas import AdministrationBatch, BindRole
from aris.core.access.schemas import AccessContract, ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.schemas import NotificationDeliveryError
from aris.core.scheduler.models import ScheduledJobRow
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.interfaces.members.general_hardware import GeneralNode
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.plugins.host import RunReadWorkflow
from aris.plugins.registry_schemas import ChangeReadWorkflowState, SaveReadWorkflow
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_runs import ReadSubscriptionClaim, ReadSubscriptionRuns
from aris.plugins.subscription_schemas import (
    StopReadSubscription,
    SubscriptionDraft,
    SubscriptionQuery,
    SubscriptionRescheduleDraft,
    subscription_run_id,
)
from tests.test_member_portal_api import login, perform, post
from tests.test_member_portal_core import MEMBER_TOKEN, members
from tests.test_member_reservation_changes import seed as seed_reservations
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_personal_reminders import CONTEXT, execution, reminders
from tests.test_personal_reminders import create as create_reminder
from tests.test_workflow_registry import context
from tests.test_workflow_reminder_handoffs import build

__all__ = ["members", "reminders"]


@pytest.fixture
def subscriptions(reminders, settings):
    app, graph, _ = build(reminders, settings)
    service = graph.subscriptions
    assert service is not None
    transport = FixtureTransport(service.sessions)
    return SimpleNamespace(
        s=reminders,
        app=app,
        graph=graph,
        service=service,
        runs=ReadSubscriptionRuns(service),
        transport=transport,
        dispatcher=NotificationDispatcher(service.notifications, LIMITS, transport),
    )


def actor(state, member=False):
    subject = (
        state.s.subject
        if not member
        else ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER")
    )
    return ExternalCommandActor(subject=subject, request_id="fixture-scheduled-read")


def preview(state, *, manifest=None, member=False, finite=False):
    manifest = manifest or state.service.sources.registry.builtins[0]
    first = state.s.clock[0] + timedelta(minutes=5)
    request = SubscriptionDraft(
        id=uuid4(),
        workflow=RunReadWorkflow(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            fingerprint=manifest.fingerprint,
            parameters={}
            if manifest.plugin_id in ("plugin.aris.own_reminders", "plugin.aris.own_agenda")
            else {"node_id": "node-a"},
        ),
        first_at=first,
        repeat={
            "frequency": "daily",
            "timezone": "UTC",
            **({"until": first.date()} if finite else {}),
        },
    )
    return state.service.preview(actor(state, member), request)


def create(state, *, manifest=None, member=False, finite=False):
    value = preview(state, manifest=manifest, member=member, finite=finite)
    with TestClient(state.app) as client:
        login(client, MEMBER_TOKEN if member else None) if member else login(client)
        saved = perform(
            client,
            state.graph,
            value.command,
            value.request.model_dump(mode="json"),
            "scheduled-create-" + uuid4().hex,
        )
        assert saved["outcome"]["state"] == "succeeded", saved
    return value.request


def count(state, model):
    with state.service.sessions() as db:
        return db.scalar(select(func.count()).select_from(model))


def due(state, request):
    state.s.clock[0] = request.first_at
    tick = state.service.scheduler.run_once(CONTEXT)
    assert tick.state == "completed", tick


def stop(state, request):
    current = state.service.read(actor(state), SubscriptionQuery()).subscriptions[0]
    with state.service.sessions.begin() as db:
        return state.service.stop_in_transaction(
            db,
            execution(state.s),
            StopReadSubscription(id=request.id, expected_version=current.version),
        )


def test_preview_never_reads_or_schedules_and_only_confirmed_owner_can_save(subscriptions):
    t = subscriptions

    def no_read(*_):
        pytest.fail("Preview executed a role query")

    old = t.service.sources.runtime
    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("vega.hardware.general", NodeInput, GeneralNode, no_read),)
    )
    value = preview(t)
    assert count(t, ReadSubscriptionRow) == count(t, ScheduledJobRow) == 0
    with TestClient(t.app) as client:
        login(client)
        payload = value.request.model_dump(mode="json")
        response = post(
            client,
            "/internal/commands",
            {"command": value.command, "parameters": payload},
            "scheduled-unconfirmed",
        )
        assert response.status_code == 202 and count(t, ReadSubscriptionRow) == 0
        for key in ("owner_id", "recipient", "token"):
            response = post(
                client,
                "/internal/commands",
                {"command": value.command, "parameters": {**payload, key: str(t.s.member)}},
                "scheduled-forged-" + key,
            )
            assert response.status_code == 422
        result = perform(client, t.graph, value.command, payload, "scheduled-confirm")
        assert result["outcome"]["state"] == "succeeded"
        assert count(t, ReadSubscriptionRow) == count(t, ScheduledJobRow) == 1
        duplicate = perform(client, t.graph, value.command, payload, "scheduled-confirm-again")
        assert duplicate["outcome"]["result"]["id"] == str(value.request.id)
        assert count(t, ReadSubscriptionRow) == count(t, ScheduledJobRow) == 1
        page = post(
            client,
            "/internal/members/general",
            {"intent": "read_workflow_subscriptions"},
            accept=WORKSPACE_MEDIA_TYPE,
        )
        assert page.status_code == 200 and len(page.json()["subscriptions"]) == 1
    t.service.sources.runtime = old
    with pytest.raises(DomainError) as bad:
        preview(t, manifest=t.service.sources.registry.builtins[2])
    assert bad.value.code == "SUBSCRIPTION_NOT_SUPPORTED"
    assert not t.service.read(actor(t, True), SubscriptionQuery()).subscriptions


def test_one_due_run_queues_one_own_notice_and_ordinary_reminders_do_not_dispatch_it(subscriptions):
    t = subscriptions
    request = create(t, finite=True)
    assert t.runs.run_once() is None
    due(t, request)
    with ThreadPoolExecutor(2) as pool:
        values = list(pool.map(lambda _: t.runs.run_once(), range(2)))
    assert values.count("ready") == 1
    assert count(t, ReadSubscriptionRunRow) == count(t, NotificationOutbox) == 1
    # The old reminder dispatcher has an independent template filter.
    assert t.s.dispatcher.run_once() is None
    saved = t.service.read(actor(t), SubscriptionQuery(state="history")).subscriptions[0]
    assert saved.state == "completed" and saved.next_due_at is None
    assert (
        "未知" in saved.last_result.content.summary
        and "空闲" not in saved.last_result.content.summary
    )
    assert t.dispatcher.run_once().state == "delivered"
    assert len(t.transport.sent) == 1 and t.transport.sent[0].target.external_id == "UADMIN"
    assert t.runs.run_once() is None and t.dispatcher.run_once() is None
    assert t.runs.next_due_at() is None


class NodeInput(AccessContract):
    node_id: str


@pytest.mark.parametrize("reschedule", [False, True])
def test_stop_while_reading_holds_no_lease_transaction_and_discards_late_result(
    subscriptions, reschedule
):
    t = subscriptions
    request = create(t)
    due(t, request)
    entered, finish = Event(), Event()
    engine = t.service.sessions.kw["bind"]
    transactions = []

    def begin(conn):
        transactions.append(conn)

    def end(conn):
        transactions.remove(conn)

    def read(_actor, value):
        assert not transactions, "A lease or authorization transaction surrounded role I/O"
        entered.set()
        assert finish.wait(5)
        return GeneralNode(node_id=value.node_id, status="UNKNOWN", telemetry_status="MISSING")

    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("vega.hardware.general", NodeInput, GeneralNode, read),)
    )
    event.listen(engine, "begin", begin)
    event.listen(engine, "commit", end)
    event.listen(engine, "rollback", end)
    try:
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(t.runs.run_once)
            try:
                assert entered.wait(5)
                if reschedule:
                    current = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
                    change = t.service.preview_reschedule(
                        actor(t),
                        SubscriptionRescheduleDraft(
                            previous={"id": current.id, "expected_version": current.version},
                            replacement_id=uuid4(),
                            first_at=t.s.clock[0] + timedelta(minutes=10),
                            repeat=current.repeat,
                        ),
                    )
                    with TestClient(t.app) as client:
                        login(client)
                        saved = perform(
                            client,
                            t.graph,
                            change.command,
                            change.request.model_dump(mode="json"),
                            "reschedule-active-read",
                        )
                    result = saved["outcome"]["result"]
                    assert result["previous"]["state"] == "stopped"
                    assert result["replacement"]["state"] == "active"
                else:
                    assert stop(t, request).state == "stopped"
            finally:
                finish.set()
            assert future.result(5) == "lost_claim"
    finally:
        event.remove(engine, "begin", begin)
        event.remove(engine, "commit", end)
        event.remove(engine, "rollback", end)
    assert count(t, NotificationOutbox) == 0
    assert t.runs.run_once() is None


def test_reclaimed_read_lease_rejects_old_completion_and_retries_are_finite(subscriptions):
    t = subscriptions
    request = create(t)
    due(t, request)
    first = t.runs.claim()
    assert isinstance(first, ReadSubscriptionClaim)
    t.s.clock[0] += timedelta(seconds=31)
    replacement = t.runs.claim()
    assert isinstance(replacement, ReadSubscriptionClaim) and replacement.token != first.token
    assert t.runs.finish(first, None, "READ_INTERRUPTED") == "lost_claim"
    assert t.runs.finish(replacement, None, "READ_DEPENDENCY_UNAVAILABLE") == "retry"
    assert t.runs.run_once() is None
    t.s.clock[0] += timedelta(seconds=60)
    third = t.runs.claim()
    assert isinstance(third, ReadSubscriptionClaim)
    assert t.runs.finish(third, None, "READ_DEPENDENCY_UNAVAILABLE") == "unavailable"
    assert t.runs.run_once() is None and t.runs.next_due_at() is None
    assert count(t, NotificationOutbox) == 0
    value = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert value.last_result.reason == "READ_DEPENDENCY_UNAVAILABLE"
    assert value.next_due_at > t.s.clock[0]


def test_source_revision_replacement_blocks_delivery_and_does_not_inherit_reenabled_source(
    subscriptions,
):
    t = subscriptions
    registry = t.service.sources.registry
    base = registry.builtins[0]
    manifest = base.model_copy(
        update={
            "plugin_id": "plugin.fixture.scheduled",
            "provided_tools": ("plugin.fixture.scheduled.run",),
        }
    )
    with t.service.sessions.begin() as db:
        registry.change(
            db,
            context(t.s.admin),
            SaveReadWorkflow(
                manifest_json=manifest.model_dump_json(),
                expected_revision=0,
                approved_permissions=manifest.permissions,
                enabled=True,
            ),
        )
    request = create(t, manifest=manifest)
    due(t, request)
    assert t.runs.run_once() == "ready"
    for revision, state in ((1, "disabled"), (2, "enabled")):
        with t.service.sessions.begin() as db:
            registry.change(
                db,
                context(t.s.admin),
                ChangeReadWorkflowState(
                    plugin_id=manifest.plugin_id, expected_revision=revision, state=state
                ),
            )
    assert t.dispatcher.run_once().state == "failed" and not t.transport.sent
    view = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert view.last_result.content is None and view.last_result.reason == "READ_ACCESS_CHANGED"
    t.s.clock[0] = view.next_due_at
    assert t.service.scheduler.run_once(CONTEXT).state == "completed"
    assert t.runs.run_once() == "paused"
    assert t.service.read(actor(t), SubscriptionQuery()).subscriptions[0].state == "paused"


def test_node_permission_revoked_after_read_hides_saved_facts_and_refuses_send(subscriptions):
    t = subscriptions
    request = create(t, member=True)
    due(t, request)
    assert t.runs.run_once() == "ready"
    t.s.graph.portal.members.administration.apply(
        context_admin(t),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=t.s.member,
                    role_name="member",
                    scope={"type": "global", "id": "*"},
                    present=False,
                ),
            )
        ),
    )
    assert t.dispatcher.run_once().state == "failed" and not t.transport.sent
    view = t.service.read(actor(t, True), SubscriptionQuery()).subscriptions[0]
    assert view.last_result.content is None
    assert t.service.read(actor(t), SubscriptionQuery()).subscriptions == ()


def context_admin(t):
    from aris.core.access.admin_schemas import AdministrationContext

    return AdministrationContext(
        actor_id=t.s.admin,
        request_id="fixture-revoke-node-read",
        reason="Test current scheduled read scope",
    )


def test_missed_calendar_skips_backlog_and_honors_finite_end(subscriptions):
    t = subscriptions
    request = create(t)
    t.s.clock[0] = request.first_at + timedelta(days=4, hours=1)
    assert t.service.scheduler.run_once(CONTEXT).state == "completed"
    saved = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert saved.skipped == 5 and saved.next_due_at == request.first_at + timedelta(days=5)
    assert saved.last_result.state == "skipped" and t.runs.run_once() is None
    assert count(t, NotificationOutbox) == 0
    stop(t, request)
    finite = create(t, finite=True)
    t.s.clock[0] = finite.first_at + timedelta(days=10)
    assert t.service.scheduler.run_once(CONTEXT).state == "completed"
    view = t.service.read(actor(t), SubscriptionQuery(state="history")).subscriptions
    finished = next(row for row in view if row.id == finite.id)
    assert finished.state == "completed" and finished.skipped == 1
    assert finished.next_due_at is None and t.runs.next_due_at() is None


def test_empty_query_runtime_sleeps_and_only_committed_work_restarts_it(subscriptions):
    from aris.apps.worker.read_subscriptions import ReadSubscriptionRuntime

    t = subscriptions
    calls = []
    engine = t.service.sessions.kw["bind"]

    def query(*args):
        calls.append(args[2].split()[0])

    event.listen(engine, "before_cursor_execute", query)

    async def exercise():
        runtime = ReadSubscriptionRuntime(t.runs, t.dispatcher)
        try:
            await runtime.start()
            for _ in range(100):
                if calls and not runtime.wakeup.is_set():
                    await asyncio.sleep(0.03)
                    break
                await asyncio.sleep(0.01)
            initial = len(calls)
            assert initial > 0
            await asyncio.sleep(0.08)
            assert len(calls) == initial, "The empty queue repeated its database checks"
            runtime.notify()
            for _ in range(100):
                if len(calls) > initial:
                    break
                await asyncio.sleep(0.01)
            assert len(calls) > initial
        finally:
            await runtime.close()
        assert runtime.state == "stopped"

    try:
        asyncio.run(exercise())
    finally:
        event.remove(engine, "before_cursor_execute", query)


def test_postgres_slow_query_does_not_block_ordinary_reminders_with_one_shared_listener(
    subscriptions, settings
):
    from aris.apps.worker.read_subscriptions import ReadSubscriptionRuntime
    from aris.apps.worker.reminders import ReminderRuntime

    t = subscriptions
    if t.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL committed wake hints and concurrent reminder runtime")
    request = create(t)
    with TestClient(t.app) as client:
        login(client)
        saved = perform(
            client,
            t.graph,
            "reminder.create_own",
            {
                "id": str(uuid4()),
                "due_at": request.first_at.isoformat(),
                "text": "Independent synthetic reminder",
            },
            "scheduled-slow-other-reminder",
        )
        assert saved["outcome"]["state"] == "succeeded"
    entered, finish = Event(), Event()

    def read(_actor, value):
        entered.set()
        assert finish.wait(5)
        return GeneralNode(node_id=value.node_id, status="UNKNOWN", telemetry_status="MISSING")

    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("vega.hardware.general", NodeInput, GeneralNode, read),)
    )
    original = t.graph.portal.reminders.service
    original_transport = FixtureTransport(t.service.sessions)
    dispatcher = NotificationDispatcher(original.notifications, LIMITS, original_transport)
    query_runtime = ReadSubscriptionRuntime(t.runs, t.dispatcher)
    runtime = ReminderRuntime(original, dispatcher, settings.database_url, queries=query_runtime)
    t.s.clock[0] = request.first_at

    async def exercise():
        try:
            await runtime.start()
            for _ in range(400):
                if entered.is_set() and original_transport.sent:
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set() and len(original_transport.sent) == 1
            assert not t.transport.sent, "Query completed while its role read was still blocked"
            assert not hasattr(query_runtime, "listener"), "The query companion added a PG listener"
            finish.set()
            for _ in range(400):
                if t.transport.sent:
                    break
                await asyncio.sleep(0.01)
            assert len(t.transport.sent) == 1
        finally:
            finish.set()
            await runtime.close()

    asyncio.run(exercise())


def test_core_calendar_refusal_pauses_the_plan_instead_of_showing_a_past_active_deadline(
    subscriptions,
):
    t = subscriptions
    request = create(t)

    def grant(present):
        t.s.graph.portal.members.administration.apply(
            context_admin(t),
            AdministrationBatch(
                changes=(
                    BindRole(
                        user_id=t.s.admin,
                        role_name="fixture-reminder",
                        scope={"type": "global", "id": "*"},
                        present=present,
                    ),
                )
            ),
        )

    grant(False)
    t.s.clock[0] = request.first_at
    assert t.service.scheduler.run_once(CONTEXT).state == "blocked"
    assert t.runs.run_once() == "paused"
    assert t.runs.run_once() is None and count(t, NotificationOutbox) == 0
    grant(True)
    view = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert (
        view.state == "paused" and view.next_due_at is None and view.reason == "PERMISSION_DENIED"
    )
    assert stop(t, request).state == "stopped"


def test_invalid_calendar_and_non_string_parameters_are_safe_422_without_role_calls(subscriptions):
    t = subscriptions
    value = preview(t)
    base = {
        "id": str(value.request.id),
        "workflow": value.request.workflow.model_dump(mode="json"),
        "first_at": value.request.first_at.isoformat(),
        "repeat": value.request.repeat.model_dump(mode="json"),
    }
    with TestClient(t.app) as client:
        _, session = login(client)
        assert session["scheduled_queries_available"]
        for changes in (
            {"workflow": {**base["workflow"], "parameters": {"node_id": 3}}},
            {"repeat": {**base["repeat"], "until": "2020-01-01"}},
            {"first_at": t.s.clock[0].isoformat()},
        ):
            response = post(
                client,
                "/internal/members/general",
                {"intent": "preview_read_subscription", "request": {**base, **changes}},
                accept=WORKSPACE_MEDIA_TYPE,
            )
            assert response.status_code == 422, response.text
    assert count(t, ReadSubscriptionRow) == count(t, ReadSubscriptionRunRow) == 0


def test_old_presentation_copies_retire_after_thirty_days_keep_last32_and_unknown_delivery(
    subscriptions,
):
    t = subscriptions
    request = create(t)
    for day in range(40):
        t.s.clock[0] = request.first_at + timedelta(days=day)
        assert t.service.scheduler.run_once(CONTEXT).state == "completed"
        assert t.runs.run_once() == "ready"
        t.transport.error = (
            NotificationDeliveryError("FIXTURE_UNKNOWN", outcome_unknown=True)
            if day == 0
            else NotificationDeliveryError("FIXTURE_FAILED")
            if day == 1
            else None
        )
        assert t.dispatcher.run_once().state == (
            "uncertain" if day == 0 else "failed" if day == 1 else "delivered"
        )
    with t.service.sessions() as db:
        assert db.get(ReadSubscriptionRunRow, str(subscription_run_id(request.id, 0))) is not None
        assert db.get(ReadSubscriptionRunRow, str(subscription_run_id(request.id, 1))) is None
        assert (
            db.get(ReadSubscriptionRunRow, str(subscription_run_id(request.id, 39))).state
            == "ready"
        )
    assert count(t, ReadSubscriptionRunRow) == 33
    assert count(t, NotificationOutbox) == 40, (
        "Original delivery evidence was deleted with presentation copies"
    )
    value = t.service.read(actor(t), SubscriptionQuery()).subscriptions[0]
    assert value.last_result.state == "ready" and value.last_result.delivery_state == "delivered"


def test_full_own_page_batches_saved_results_and_delivery_states_without_per_row_queries(
    subscriptions,
):
    t = subscriptions
    requests = [create(t) for _ in range(20)]
    t.s.clock[0] = requests[0].first_at
    for _ in requests:
        assert t.service.scheduler.run_once(CONTEXT).state == "completed"
        assert t.runs.run_once() == "ready"
        assert t.dispatcher.run_once().state == "delivered"
    engine = t.service.sessions.kw["bind"]
    calls = []

    def query(*args):
        calls.append(args[2].split()[0])

    event.listen(engine, "before_cursor_execute", query)
    try:
        one = t.service.read(actor(t), SubscriptionQuery(limit=1))
        one_queries = len(calls)
        calls.clear()
        full = t.service.read(actor(t), SubscriptionQuery())
        assert len(full.subscriptions) == 20 and len(calls) == one_queries
        assert {row.id for row in full.subscriptions} == {row.id for row in requests}
        assert all(row.last_result.delivery_state == "delivered" for row in full.subscriptions)
        following = t.service.read(actor(t), SubscriptionQuery(before=one.next_before))
        assert len(following.subscriptions) == 19
        assert full.subscriptions[0].id not in {row.id for row in following.subscriptions}
    finally:
        event.remove(engine, "before_cursor_execute", query)


def test_scheduling_checks_original_tool_input_model_without_invoking_the_tool(subscriptions):
    t = subscriptions
    registry = t.service.sources.registry
    base = registry.builtins[1]
    period = base.parameters[1].model_copy(update={"choices": (), "default": "invalid-period"})
    manifest = base.model_copy(
        update={
            "plugin_id": "plugin.fixture.badinput",
            "provided_tools": ("plugin.fixture.badinput.run",),
            "parameters": (base.parameters[0], period),
            "permissions": ("lyra.usage.mine",),
            "steps": (base.steps[1],),
            "max_calls": 1,
        }
    )
    with t.service.sessions.begin() as db:
        registry.change(
            db,
            context(t.s.admin),
            SaveReadWorkflow(
                manifest_json=manifest.model_dump_json(),
                expected_revision=0,
                approved_permissions=manifest.permissions,
                enabled=True,
            ),
        )
    with pytest.raises(DomainError) as bad:
        preview(t, manifest=manifest)
    assert bad.value.code == "TOOL_INPUT_INVALID" and bad.value.status == 422
    assert count(t, ReadSubscriptionRow) == count(t, ReadSubscriptionRunRow) == 0


def test_scheduled_pending_digest_is_owner_only_and_does_not_copy_reminder_text(subscriptions):
    t = subscriptions
    template = next(
        m for m in t.service.sources.registry.builtins if m.plugin_id == "plugin.aris.own_reminders"
    )
    own = create_reminder(t.s, body="private note")
    create_reminder(t.s, t.s.member, body="another note")
    request = create(t, manifest=template, finite=True)
    assert count(t, NotificationOutbox) == 0
    due(t, request)
    assert t.runs.run_once() == "ready"
    page = t.service.read(actor(t), SubscriptionQuery(state="history"))
    notice = page.subscriptions[0].last_result.content
    assert "本人待办提醒：1 条" in notice.summary
    assert own.due_at.strftime("%m/%d %H:%M") in notice.summary
    assert "note" not in page.model_dump_json() and str(own.id) not in page.model_dump_json()
    assert not t.service.read(actor(t, True), SubscriptionQuery(state="history")).subscriptions
    assert t.dispatcher.run_once().state == "delivered"
    assert len(t.transport.sent) == 1 and t.transport.sent[0].target.external_id == "UADMIN"


@pytest.mark.parametrize("has_own", [False, True])
def test_pending_only_requires_own_items_and_keeps_private_history(subscriptions, has_own):
    t = subscriptions
    template = next(
        m for m in t.service.sources.registry.builtins if m.plugin_id == "plugin.aris.own_reminders"
    )
    other = preview(t).request
    with pytest.raises(DomainError):
        t.service.preview(actor(t), other.model_copy(update={"notify": "if_pending"}))
    create_reminder(t.s, t.s.member, body="other private reminder")
    if has_own:
        create_reminder(t.s, body="own private reminder")
    base = preview(t, manifest=template, finite=True).request
    value = t.service.preview(
        actor(t),
        SubscriptionDraft(
            id=base.id,
            workflow=base.workflow,
            first_at=base.first_at,
            repeat=base.repeat,
            notify="if_pending",
        ),
    )
    with TestClient(t.app) as client:
        login(client)
        saved = perform(
            client,
            t.graph,
            value.command,
            value.request.model_dump(mode="json"),
            "pending-only-" + uuid4().hex,
        )
        assert saved["outcome"]["state"] == "succeeded"
    due(t, value.request)
    assert t.runs.run_once() == "ready"
    history = t.service.read(actor(t), SubscriptionQuery(state="history"))
    plan = history.subscriptions[0]
    assert plan.notify == "if_pending"
    assert plan.last_result.state == "ready"
    assert "private reminder" not in history.model_dump_json()
    assert count(t, NotificationOutbox) == int(has_own)
    if has_own:
        assert plan.last_result.reason is None
        assert t.dispatcher.run_once().state == "delivered"
        assert t.transport.sent[0].target.external_id == "UADMIN"
    else:
        assert plan.last_result.reason == "NO_PENDING_REMINDERS"
        assert "暂无待办" in plan.last_result.content.summary
        assert plan.last_result.delivery_state is None


@pytest.mark.parametrize("upcoming", [False, True])
def test_agenda_notifications_are_opt_in_scoped_and_do_not_copy_purpose(subscriptions, upcoming):
    t = subscriptions
    manifest = next(
        m for m in t.service.sources.registry.builtins if m.plugin_id == "plugin.aris.own_agenda"
    )
    with pytest.raises(DomainError):
        preview(t, manifest=manifest)
    seed_reservations(t.s.manager, t.s.admin, t.s.member)
    if not upcoming:
        t.s.clock[0] += timedelta(days=1)
    other = preview(t).request
    with pytest.raises(DomainError):
        t.service.preview(actor(t), other.model_copy(update={"notify": "if_upcoming"}))
    draft = preview(t, manifest=manifest, finite=True).request
    value = t.service.preview(
        actor(t),
        SubscriptionDraft(
            id=draft.id,
            workflow=draft.workflow,
            first_at=draft.first_at,
            repeat=draft.repeat,
            notify="if_upcoming",
        ),
    )
    with TestClient(t.app) as client:
        login(client)
        saved = perform(
            client,
            t.graph,
            value.command,
            value.request.model_dump(mode="json"),
            "agenda-" + uuid4().hex,
        )
        assert saved["outcome"]["state"] == "succeeded"
    due(t, value.request)
    assert t.runs.run_once() == "ready"
    plan = t.service.read(actor(t), SubscriptionQuery(state="history")).subscriptions[0]
    assert plan.notify == "if_upcoming"
    result = plan.last_result
    assert count(t, NotificationOutbox) == int(upcoming)
    assert "Portal test" not in plan.model_dump_json()
    assert "fixture-gpu" not in plan.model_dump_json()
    if upcoming:
        assert result.reason is None
        assert result.content.summary.count("已预约") == 2
        assert result.content.summary.count("进行中") == 1
        assert t.dispatcher.run_once().state == "delivered"
        assert t.transport.sent[0].target.external_id == "UADMIN"
    else:
        assert result.reason == "NO_UPCOMING_RESERVATIONS"
        assert result.delivery_state is None
        assert "没有进行中" in result.content.summary
