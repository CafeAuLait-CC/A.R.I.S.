import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.apps.worker.reminders import ReminderRuntime
from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
)
from aris.core.access.member_schemas import EditMember
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import build_engine, session_factory
from aris.core.db_wakeup import DatabaseWorkListener
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.schemas import NotificationDeliveryError
from aris.core.scheduler.models import ScheduledJobRow
from aris.core.scheduler.schemas import SchedulerContext
from aris.interfaces.members.reminders import REMINDER_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.schemas import (
    GLOBAL,
    PERMISSION,
    WAKE_CHANNEL,
    CancelReminder,
    CreateReminder,
    ReminderQuery,
)
from tests.test_member_portal_api import login, perform, post
from tests.test_member_portal_core import ADMIN_TOKEN, MEMBER_TOKEN, apply, issue, register
from tests.test_member_portal_core import members as members
from tests.test_notifications import LIMITS, FixtureTransport

CONTEXT = SchedulerContext(request_id="fixture-personal-reminder")


@pytest.fixture
def reminders(members, settings):
    manager, admin, subject, clock = members
    member = register(manager, admin)
    issue(manager, admin, member)
    config = MemberRuntimeConfig(
        namespace=manager.administration.namespace,
        node_ids=("node-a",),
        origin="http://testserver",
        user_tokens=({"subject": subject, "token": SecretStr(ADMIN_TOKEN)},),
        confirmation_key=SecretStr("fixture-reminder-confirmation-key-123456789"),
        reminder_user_ids=("UADMIN", "UMEMBER"),
    )
    slack = SlackSettings(_env_file=None, team_id="", bot_token="", signing_secret="")
    graph = build_member_components(
        manager.sessions, settings, slack, config, clock=lambda: clock[0]
    )
    graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=admin, request_id="fixture-reminder-grants", reason="Test own reminders"
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="fixture-reminder", permissions=(PERMISSION,)),
                *(
                    BindRole(user_id=user, role_name="fixture-reminder", scope=GLOBAL, present=True)
                    for user in (admin, member)
                ),
            )
        ),
    )
    service = graph.portal.reminders.service
    transport = FixtureTransport(manager.sessions)
    dispatcher = NotificationDispatcher(service.notifications, LIMITS, transport)
    app = create_app(
        settings,
        slack,
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
    )
    return SimpleNamespace(
        manager=manager,
        admin=admin,
        member=member,
        subject=subject,
        clock=clock,
        graph=graph,
        service=service,
        scheduler=service.scheduler,
        transport=transport,
        dispatcher=dispatcher,
        app=app,
    )


def execution(state, owner=None):
    return CommandExecution(
        actor_id=owner or state.admin,
        request_id="fixture-reminder-operation",
        command_id=uuid4(),
        scope=GLOBAL,
    )


def create(state, owner=None, *, due=None, body="Synthetic reminder"):
    value = CreateReminder(
        id=uuid4(), due_at=due or state.clock[0] + timedelta(minutes=10), text=body
    )
    with state.manager.sessions.begin() as db:
        state.service.create_in_transaction(db, execution(state, owner), value)
    return value


def count(state, model):
    with state.manager.sessions() as db:
        return db.scalar(select(func.count()).select_from(model))


def test_personal_reminder_requires_confirmation_and_current_cookie_and_cannot_choose_owner(
    reminders,
):
    s = reminders
    parameters = CreateReminder(
        id=uuid4(), due_at=s.clock[0] + timedelta(minutes=10), text="Own test only"
    ).model_dump(mode="json")
    with TestClient(s.app) as client:
        assert (
            client.post(
                "/internal/members/general",
                json={},
                headers={"Accept": REMINDER_MEDIA_TYPE, "Origin": "http://testserver"},
            ).status_code
            == 401
        )
        _, session = login(client)
        assert session["reminders_available"]
        assert (
            client.post(
                "/internal/members/general",
                json={},
                headers={"Accept": REMINDER_MEDIA_TYPE, "Origin": "http://testserver"},
            ).status_code
            == 403
        )
        pending = post(
            client,
            "/internal/commands",
            {"command": "reminder.create_own", "parameters": parameters},
            "not-confirmed",
        )
        assert (
            pending.status_code == 202 and count(s, ReminderRow) == count(s, ScheduledJobRow) == 0
        )
        cid = pending.json()["outcome"]["command_id"]
        assert (
            post(
                client, "/internal/commands/" + cid + "/withdraw", {}, "withdraw-reminder"
            ).status_code
            == 200
        )
        assert s.graph.worker.run_once() is None and count(s, ReminderRow) == 0
        result = perform(client, s.graph, "reminder.create_own", parameters, "create-reminder")
        assert result["outcome"]["result"]["state"] == "scheduled"
        assert (
            count(s, ReminderRow) == count(s, ScheduledJobRow) == 1
            and count(s, NotificationOutbox) == 0
        )
        assert (
            perform(client, s.graph, "reminder.create_own", parameters, "create-same-reminder")[
                "outcome"
            ]["result"]["id"]
            == parameters["id"]
        )
        assert count(s, ScheduledJobRow) == 1
        for extra in (
            {"owner_id": str(s.member)},
            {"recipient": "someone"},
            {"subject": s.subject.model_dump(mode="json")},
        ):
            assert (
                post(
                    client,
                    "/internal/commands",
                    {"command": "reminder.create_own", "parameters": {**parameters, **extra}},
                    "forged-" + uuid4().hex,
                ).status_code
                == 422
            )
        assert (
            post(
                client,
                "/internal/members/general",
                {"owner_id": str(s.member)},
                accept=REMINDER_MEDIA_TYPE,
            ).status_code
            == 422
        )
        rows = post(client, "/internal/members/general", {}, accept=REMINDER_MEDIA_TYPE)
        assert rows.headers["cache-control"] == "no-store" and rows.headers["vary"] == "Accept"
        assert rows.json()["page"]["reminders"][0]["text"] == parameters["text"]
        post(client, "/internal/members/logout", {})
        login(client, MEMBER_TOKEN)
        assert (
            post(client, "/internal/members/general", {}, accept=REMINDER_MEDIA_TYPE).json()[
                "page"
            ]["reminders"]
            == []
        )
        denied = post(
            client,
            "/internal/members/general",
            {"after": parameters["id"]},
            accept=REMINDER_MEDIA_TYPE,
        )
        assert denied.status_code == 404


def test_due_execution_is_atomic_cancelled_work_stops_and_late_work_expires(reminders, monkeypatch):
    s = reminders
    first = create(s)
    assert s.scheduler.next_due_at() == first.due_at
    assert s.scheduler.run_once(CONTEXT).state == "idle"
    with s.manager.sessions.begin() as db:
        s.service.cancel_in_transaction(
            db, execution(s), CancelReminder(id=first.id, expected_version=1)
        )
    assert s.scheduler.next_due_at() is None
    second = create(s, due=s.clock[0] + timedelta(days=180))
    original = s.service.notifications.enqueue

    def failed(db, intent):
        original(db, intent)
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Synthetic rollback", 503)

    monkeypatch.setattr(s.service.notifications, "enqueue", failed)
    s.clock[0] = second.due_at
    assert s.scheduler.run_once(CONTEXT).state == "retry"
    with s.manager.sessions() as db:
        assert db.get(ReminderRow, str(second.id)).state == "scheduled"
    assert count(s, NotificationOutbox) == 0
    monkeypatch.setattr(s.service.notifications, "enqueue", original)
    s.clock[0] = s.scheduler.next_due_at()
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    assert count(s, NotificationOutbox) == 1
    assert s.dispatcher.run_once().state == "delivered"
    assert s.dispatcher.run_once() is None and s.scheduler.next_due_at() is None
    assert len(s.transport.sent) == 1 and s.transport.sent[0].content.summary == second.text
    with s.manager.sessions.begin() as db:
        with pytest.raises(DomainError) as started:
            s.service.cancel_in_transaction(
                db, execution(s), CancelReminder(id=second.id, expected_version=1)
            )
        assert started.value.code == "CONFLICT"
    late = create(s)
    s.clock[0] = late.due_at + timedelta(days=1, seconds=1)
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    assert count(s, NotificationOutbox) == 1 and s.dispatcher.next_due_at() is None
    with s.manager.sessions() as db:
        assert db.get(ReminderRow, str(late.id)).state == "expired"


def test_notification_uncertainty_and_current_deactivation_never_send_again(reminders):
    s = reminders
    first = create(s)
    s.clock[0] = first.due_at
    s.scheduler.run_once(CONTEXT)
    s.transport.error = NotificationDeliveryError("UNKNOWN", outcome_unknown=True)
    assert s.dispatcher.run_once().state == "uncertain"
    assert s.dispatcher.run_once() is None and len(s.transport.sent) == 1
    with TestClient(s.app) as client:
        login(client)
        history = post(
            client, "/internal/members/general", {"state": "history"}, accept=REMINDER_MEDIA_TYPE
        )
        assert history.json()["page"]["reminders"][0]["delivery"] == "uncertain"
    second = create(s, s.member)
    s.clock[0] = second.due_at
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    apply(s.manager, s.admin, (EditMember(user_id=s.member, active=False),))
    s.transport.error = None
    assert s.dispatcher.run_once().state == "failed"
    assert len(s.transport.sent) == 1


def test_reminder_schema_scope_limits_and_keyset_are_enforced(reminders):
    s = reminders
    for text in (" ", "bad\x00text", "x" * 1001):
        with pytest.raises(ValidationError):
            CreateReminder(id=uuid4(), due_at=s.clock[0], text=text)
    for delta in (timedelta(seconds=59), timedelta(days=367)):
        with pytest.raises(DomainError) as invalid:
            create(s, due=s.clock[0] + delta)
        assert invalid.value.code == "REMINDER_TIME_INVALID"
    later = create(s, due=s.clock[0] + timedelta(hours=2), body="later")
    early = create(s, due=s.clock[0] + timedelta(minutes=1), body="early")
    page = s.service.read(s.subject, ReminderQuery(limit=1))
    assert [row.id for row in page.reminders] == [early.id] and page.next_cursor == early.id
    assert (
        s.service.read(s.subject, ReminderQuery(limit=1, after=page.next_cursor)).reminders[0].id
        == later.id
    )
    s.graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=s.admin,
            request_id="fixture-revoke-reminders",
            reason="Revoke own reminder permission",
        ),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=s.admin, role_name="fixture-reminder", scope=GLOBAL, present=False
                ),
            )
        ),
    )
    with pytest.raises(DomainError) as revoked:
        s.service.read(s.subject, ReminderQuery())
    assert revoked.value.code == "PERMISSION_DENIED"


def test_postgres_committed_wakeup_and_due_cancel_are_serialized(reminders, settings):
    s = reminders
    if s.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL wake hints and row locks")
    ready, woke, stop = Event(), Event(), Event()
    listener = DatabaseWorkListener(
        settings.database_url, WAKE_CHANNEL, frozenset({"changed"}), woke.set
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        listening = pool.submit(
            listener.run,
            stop.is_set,
            lambda v: ready.set() if v["state"] == "database_work_listener_ready" else None,
        )
        try:
            assert ready.wait(5)
            woke.clear()
            value = CreateReminder(
                id=uuid4(), due_at=s.clock[0] + timedelta(minutes=1), text="transaction wake"
            )
            with s.manager.sessions.begin() as db:
                s.service.create_in_transaction(db, execution(s), value)
                assert not woke.wait(0.1)
            assert woke.wait(5)
        finally:
            stop.set()
        listening.result(timeout=5)
    s.clock[0] = value.due_at
    claimed = s.scheduler.claim(CONTEXT)
    barrier = Barrier(2)

    def cancel():
        barrier.wait()
        try:
            with s.manager.sessions.begin() as db:
                s.service.cancel_in_transaction(
                    db, execution(s), CancelReminder(id=value.id, expected_version=1)
                )
            return "cancelled"
        except DomainError as error:
            return error.code

    def due():
        barrier.wait()
        return s.scheduler.execute(CONTEXT, claimed).state

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(cancel), pool.submit(due)
        outcome, run = a.result(timeout=10), b.result(timeout=10)
    with s.manager.sessions() as db:
        state = db.get(ReminderRow, str(value.id)).state
    assert (outcome, run, state, count(s, NotificationOutbox)) in {
        ("cancelled", "lost_claim", "cancelled", 0),
        ("CONFLICT", "completed", "dispatching", 1),
    }


def test_empty_reminder_migration_roundtrip_and_retained_history_refuses_downgrade(settings):
    command.downgrade(Config("alembic.ini"), "0070")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    engine = build_engine(settings.database_url)
    try:
        with session_factory(engine).begin() as db:
            now = datetime.now(UTC)
            db.add(
                ReminderRow(
                    id=str(uuid4()),
                    owner_id=str(uuid4()),
                    namespace="TFIXTURE",
                    notice_event_id=str(uuid4()),
                    body="Retained fixture",
                    fingerprint="f" * 64,
                    due_at=now + timedelta(minutes=10),
                    created_at=now,
                    updated_at=now,
                    state="scheduled",
                    version=1,
                )
            )
        with pytest.raises(RuntimeError, match="Retained personal reminders"):
            command.downgrade(Config("alembic.ini"), "0070")
    finally:
        engine.dispose()


def test_reminder_runtime_sleeps_until_deadline_or_new_work_and_stops_when_empty():
    async def scenario():
        calls = []
        due = [None]
        notice = object()
        service = SimpleNamespace(clock=lambda: datetime.now(UTC), notifications=notice)

        def tick(_):
            calls.append(datetime.now(UTC))
            if due[0] is not None and service.clock() >= due[0]:
                due[0] = None
                return SimpleNamespace(state="completed")
            return SimpleNamespace(state="idle")

        service.scheduler = SimpleNamespace(run_once=tick, next_due_at=lambda: due[0])
        dispatcher = SimpleNamespace(
            service=notice, run_once=lambda: None, next_due_at=lambda: None
        )
        worker = ReminderRuntime(service, dispatcher, "postgresql+psycopg://fixture@/fixture")

        class Listener:
            def run(self, stop, emit):
                emit({"state": "database_work_listener_ready"})
                while not stop():
                    Event().wait(0.02)

        worker.listener = Listener()
        await worker.start()
        try:
            await asyncio.sleep(0.08)
            before = len(calls)
            await asyncio.sleep(0.12)
            assert len(calls) == before
            due[0] = service.clock() + timedelta(seconds=0.15)
            worker.notify()
            await asyncio.sleep(0.4)
            assert due[0] is None
            after = len(calls)
            await asyncio.sleep(0.12)
            assert len(calls) == after
        finally:
            await worker.close()
        assert worker.state == "stopped"

    asyncio.run(scenario())
