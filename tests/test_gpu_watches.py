import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.apps.worker.gpu_watches import GpuWatchRuntime
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.models import NotificationOutbox
from aris.interfaces.members.gpu_watches import GPU_WATCH_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.modules.gpu_watches.models import GpuWatchRow
from aris.modules.gpu_watches.schemas import (
    GLOBAL,
    CancelGpuWatch,
    CreateGpuWatch,
    GpuWatchQuery,
    WatchTick,
)
from aris.modules.vega.activity_schemas import ActivityGpu, NodeActivityFact
from tests.test_member_portal_api import login, perform, post
from tests.test_member_portal_core import ADMIN_TOKEN, MEMBER_TOKEN, members
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_personal_reminders import reminders

__all__ = ["members", "reminders"]


class Source:
    def __init__(self, clock):
        self.clock = clock
        self.calls = 0
        self.set(1, "busy")

    def set(self, seq, state, *, current=True, agent="agent-a", at=None):
        self.value = NodeActivityFact(
            node_id="node-a",
            agent_id=agent,
            generated_at=self.clock[0],
            observed_at=at or self.clock[0],
            sample_seq=seq,
            current=current,
            stale_after_seconds=60,
            gpus=(ActivityGpu(gpu_uuid="GPU-watch", index=0, model="Fixture GPU", state=state),),
        )

    def read_in_transaction(self, db, query):
        self.calls += 1
        return self.value.model_copy(update={"generated_at": self.clock[0]})


@pytest.fixture
def watches(reminders, settings):
    s = reminders
    config = MemberRuntimeConfig(
        namespace=s.manager.administration.namespace,
        node_ids=("node-a",),
        origin="http://testserver",
        user_tokens=({"subject": s.subject, "token": SecretStr(ADMIN_TOKEN)},),
        confirmation_key="fixture-gpu-watch-confirmation-key-123456789",
        reminder_user_ids=("UADMIN", "UMEMBER"),
        gpu_watch_user_ids=("UADMIN", "UMEMBER"),
    )
    slack = SlackSettings(_env_file=None, team_id="", bot_token="", signing_secret="")
    graph = build_member_components(
        s.manager.sessions, settings, slack, config, clock=lambda: s.clock[0]
    )
    service = graph.portal.gpu_watches.service
    source = Source(s.clock)
    service.source = source
    transport = FixtureTransport(s.manager.sessions)
    dispatcher = NotificationDispatcher(service.notifications, LIMITS, transport)
    app = create_app(
        settings,
        slack,
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
    )
    return SimpleNamespace(
        **{
            **vars(s),
            "graph": graph,
            "service": service,
            "source": source,
            "transport": transport,
            "dispatcher": dispatcher,
            "app": app,
        }
    )


def execution(s, owner=None):
    return CommandExecution(
        actor_id=owner or s.admin, request_id="fixture-gpu-watch", command_id=uuid4(), scope=GLOBAL
    )


def create(s, owner=None):
    request = CreateGpuWatch(
        id=uuid4(), node_id="node-a", expires_at=s.clock[0] + timedelta(hours=1)
    )
    with s.manager.sessions.begin() as db:
        s.service.create(db, execution(s, owner), request)
    return request


def count(s, model):
    with s.manager.sessions() as db:
        return db.scalar(select(func.count()).select_from(model))


def test_session_brackets_reminder_and_node_grants_with_current_login(watches, monkeypatch):
    portal = watches.graph.portal
    actual = portal.login.current
    seen = []
    owner_checks = []
    owner = watches.service.owner
    switched = False

    def current(token, csrf=None):
        view = actual(token, csrf)
        seen.append("session")
        if switched and len(seen) == 2:
            changed = view.principal.model_copy(update={"user_id": watches.member})
            return view.model_copy(update={"principal": changed})
        return view

    def check_owner(db, user, node=None):
        owner_checks.append(user)
        owner(db, user, node)

    with TestClient(watches.app) as client:
        login(client)
        monkeypatch.setattr(portal.login, "current", current)
        monkeypatch.setattr(watches.service, "owner", check_owner)
        response = client.get("/internal/members/session")
        assert response.status_code == 200
        assert response.json()["reminders_available"]
        assert response.json()["gpu_watch_nodes"] == ["node-a"]
        assert len(seen) == 2
        assert owner_checks == [watches.admin]
        seen.clear()
        switched = True
        rejected = client.get("/internal/members/session")
        assert rejected.status_code == 401
        assert "gpu_watch_nodes" not in rejected.json()


def test_watch_page_checks_each_node_and_rejects_changed_grants(watches, monkeypatch):
    service = watches.service
    monkeypatch.setattr(service, "nodes", ("node-a", "node-b"))
    check = service.access.require_in_transaction
    nodes = []

    def authorize(db, request):
        if request.permission == "usage.read_general":
            nodes.append(request.scope.id)
            if request.scope.id == "node-b" or len(nodes) > 2:
                raise DomainError("PERMISSION_DENIED", "Node access changed", 403)
        return check(db, request)

    monkeypatch.setattr(service.access, "require_in_transaction", authorize)
    with pytest.raises(DomainError) as error:
        service.page(watches.subject, GpuWatchQuery())
    assert error.value.status == 403
    assert nodes == ["node-a", "node-b", "node-a", "node-b"]


def test_watch_original_confirmation_owner_scope_idempotency_and_cancellation(watches):
    s = watches
    request = CreateGpuWatch(
        id=uuid4(), node_id="node-a", expires_at=s.clock[0] + timedelta(hours=1)
    )
    with TestClient(s.app) as client:
        assert (
            client.post(
                "/internal/members/general",
                json={},
                headers={"Accept": GPU_WATCH_MEDIA_TYPE, "Origin": "http://testserver"},
            ).status_code
            == 401
        )
        _, session = login(client)
        assert session["gpu_watch_nodes"] == ["node-a"]
        assert (
            client.post(
                "/internal/members/general",
                json={},
                headers={"Accept": GPU_WATCH_MEDIA_TYPE, "Origin": "http://testserver"},
            ).status_code
            == 403
        )
        for key in ("owner_id", "recipient", "subject"):
            assert (
                post(
                    client,
                    "/internal/commands",
                    {
                        "command": "gpu_watch.create_own",
                        "parameters": {**request.model_dump(mode="json"), key: "forged"},
                    },
                    "forged-" + key,
                ).status_code
                == 422
            )
        pending = post(
            client,
            "/internal/commands",
            {"command": "gpu_watch.create_own", "parameters": request.model_dump(mode="json")},
            "watch-withdraw",
        )
        assert pending.status_code == 202 and count(s, GpuWatchRow) == 0
        cid = pending.json()["outcome"]["command_id"]
        assert (
            post(
                client, "/internal/commands/" + cid + "/withdraw", {}, "withdraw-watch"
            ).status_code
            == 200
        )
        assert s.graph.worker.run_once() is None and count(s, GpuWatchRow) == 0
        result = perform(
            client, s.graph, "gpu_watch.create_own", request.model_dump(mode="json"), "create-watch"
        )
        assert (
            result["outcome"]["result"]["state"] == "waiting"
            and count(s, GpuWatchRow) == 1
            and count(s, NotificationOutbox) == 0
        )
        replay = post(
            client,
            "/internal/commands",
            {"command": "gpu_watch.create_own", "parameters": request.model_dump(mode="json")},
            "create-watch",
        )
        assert replay.status_code == 200 and replay.json()["duplicate"]
        assert count(s, GpuWatchRow) == 1
        page = post(client, "/internal/members/general", {}, accept=GPU_WATCH_MEDIA_TYPE)
        assert (
            page.status_code == 200
            and page.headers["cache-control"] == "no-store"
            and page.json()["page"]["items"][0]["id"] == str(request.id)
        )
        assert (
            post(
                client,
                "/internal/members/general",
                {"owner_id": str(s.member)},
                accept=GPU_WATCH_MEDIA_TYPE,
            ).status_code
            == 422
        )
        post(client, "/internal/members/logout", {})
        login(client, MEMBER_TOKEN)
        assert (
            post(client, "/internal/members/general", {}, accept=GPU_WATCH_MEDIA_TYPE).json()[
                "page"
            ]["items"]
            == []
        )
        with s.manager.sessions.begin() as db:
            with pytest.raises(DomainError) as denied:
                s.service.cancel(
                    db, execution(s, s.member), CancelGpuWatch(id=request.id, expected_version=1)
                )
            assert denied.value.status == 404
        post(client, "/internal/members/logout", {})
        login(client)
        perform(
            client,
            s.graph,
            "gpu_watch.cancel_own",
            {"id": str(request.id), "expected_version": 1},
            "cancel-watch",
        )
        assert s.service.tick().waiting == 0 and s.dispatcher.run_once() is None
        with s.manager.sessions() as db:
            assert db.get(GpuWatchRow, str(request.id)).state == "cancelled"


def test_watch_distinct_stable_samples_atomic_fire_parallel_workers_and_single_delivery(
    watches, settings, monkeypatch
):
    s = watches
    request = create(s)
    assert s.service.tick().waiting == 1
    for seq in (2, 3):
        s.clock[0] += timedelta(seconds=15)
        s.source.set(seq, "idle")
        assert s.service.tick().notified == 0
        assert s.service.tick().changed == 0, "the same archived observation is not another sample"
    s.clock[0] += timedelta(seconds=15)
    s.source.set(4, "idle")
    original = s.service.notifications.enqueue

    def failed(db, intent):
        original(db, intent)
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Synthetic transaction rollback", 503)

    monkeypatch.setattr(s.service.notifications, "enqueue", failed)
    with pytest.raises(DomainError):
        s.service.tick()
    assert count(s, NotificationOutbox) == 0
    with s.manager.sessions() as db:
        assert db.get(GpuWatchRow, str(request.id)).state == "waiting"
    monkeypatch.setattr(s.service.notifications, "enqueue", original)
    if settings.database_url.startswith("postgresql"):
        barrier = Barrier(2)

        def run():
            barrier.wait(timeout=5)
            return s.service.tick()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        assert sum(r.notified for r in results) == 1
    else:
        assert s.service.tick().notified == 1
    assert s.service.tick().waiting == 0 and count(s, NotificationOutbox) == 1
    assert s.dispatcher.run_once().state == "delivered"
    assert s.dispatcher.run_once() is None
    assert len(s.transport.sent) == 1 and "node-a" in s.transport.sent[0].content.summary
    page = s.service.page(s.subject, GpuWatchQuery())
    assert page.items[0].delivery_state == "delivered" and page.items[0].fired_gpu.index == 0


def test_watch_unknown_gap_regression_agent_change_expiry_and_current_send_guard(watches):
    s = watches
    request = create(s)
    s.source.set(1, "idle")
    s.service.tick()
    for seq, state, seconds in (
        (2, "unknown", 15),
        (3, "idle", 15),
        (4, "idle", 61),
        (5, "idle", 15),
    ):
        s.clock[0] += timedelta(seconds=seconds)
        s.source.set(seq, state)
        assert s.service.tick().notified == 0
    s.clock[0] += timedelta(seconds=15)
    s.source.set(1, "idle", agent="replacement-agent")
    assert s.service.tick().notified == 0
    s.clock[0] += timedelta(seconds=15)
    s.source.set(2, "idle", agent="replacement-agent")
    assert s.service.tick().notified == 0
    s.source.set(1, "idle", agent="replacement-agent")
    assert s.service.tick().notified == 0
    s.clock[0] += timedelta(seconds=15)
    s.source.set(3, "idle", agent="replacement-agent")
    assert s.service.tick().notified == 0
    s.clock[0] += timedelta(seconds=60)
    assert s.service.tick().notified == 0, "stale current=True from a source still cannot fire"
    s.clock[0] = request.expires_at
    assert s.service.tick().waiting == 0
    with s.manager.sessions() as db:
        assert db.get(GpuWatchRow, str(request.id)).state == "expired"
    create(s)
    s.source.set(10, "idle")
    s.service.tick()
    s.clock[0] += timedelta(seconds=30)
    s.source.set(11, "idle")
    assert s.service.tick().notified == 1
    s.source.set(12, "busy")
    assert s.dispatcher.run_once().state == "failed"
    assert not s.transport.sent


def test_watch_empty_runtime_ignores_sample_wakes_and_recovers_on_definition_change(watches):
    async def scenario():
        s = watches
        calls = []
        waiting = [0]

        def tick():
            calls.append("tick")
            return WatchTick(waiting=waiting[0], changed=0, notified=0, next_due_at=None)

        fake = SimpleNamespace(notifications=object(), clock=s.service.clock, tick=tick)
        dispatcher = SimpleNamespace(
            service=fake.notifications, run_once=lambda: None, next_due_at=lambda: None
        )
        runtime = GpuWatchRuntime(
            fake, dispatcher, "postgresql+psycopg://fixture@localhost/fixture"
        )
        runtime._loop = asyncio.get_running_loop()
        task = asyncio.create_task(runtime.run())

        async def until(count):
            for _ in range(100):
                if len(calls) >= count:
                    return
                await asyncio.sleep(0.001)
            raise AssertionError("Runtime did not wake")

        try:
            await until(1)
            for _ in range(20):
                runtime.notice("observed")
            await asyncio.sleep(0.02)
            assert len(calls) == 1, "no SQL polling or sample rescan when there are no watches"
            waiting[0] = 1
            runtime.notice("changed")
            await until(2)
            runtime.notice("observed")
            await until(3)
            waiting[0] = 0
            runtime.notify()
            await until(4)
            runtime.notice("observed")
            await asyncio.sleep(0.02)
            assert len(calls) == 4
            runtime.notify()
            await until(5)
        finally:
            runtime.stopping.set()
            runtime.wakeup.set()
            await task

    asyncio.run(scenario())


def test_watch_current_node_access_and_reminder_permission_are_rechecked_before_notice(watches):
    from aris.core.access.admin_schemas import (
        AdministrationBatch,
        AdministrationContext,
        BindRole,
        DefineRole,
    )

    s = watches
    first = create(s, s.member)
    s.graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=s.admin,
            request_id="fixture-revoke-watch-node",
            reason="Remove current node observations",
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="member", permissions=("identity.edit_profile", "usage.read_own")),
            )
        ),
    )
    assert s.service.tick().waiting == 0
    with s.manager.sessions() as db:
        assert db.get(GpuWatchRow, str(first.id)).state == "stopped"
    create(s)
    s.source.set(1, "idle")
    s.service.tick()
    s.clock[0] += timedelta(seconds=30)
    s.source.set(2, "idle")
    assert s.service.tick().notified == 1
    s.graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=s.admin,
            request_id="fixture-revoke-watch-delivery",
            reason="Remove personal notification permission",
        ),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=s.admin, role_name="fixture-reminder", scope=GLOBAL, present=False
                ),
            )
        ),
    )
    assert s.dispatcher.run_once().state == "failed" and not s.transport.sent
    with pytest.raises(DomainError) as denied:
        s.service.page(s.subject, GpuWatchQuery())
    assert denied.value.status == 403


def test_watch_public_vega_snapshot_uses_original_process_classifier_and_freshness(
    watches, settings
):
    from aris.modules.vega.activity_schemas import NodeActivityQuery
    from aris.modules.vega.activity_service import VegaNodeActivity
    from aris.modules.vega.models import GpuDevice, Node, NodeResource
    from tests.resource_fixtures import resource_observation, samples

    s = watches
    sample = samples()[0].model_copy(update={"memory_used_mib": 9})
    observation = resource_observation(observed_at=s.clock[0], gpus=[sample]).model_dump(
        mode="json"
    )
    observation["compute"]["reported_processes"] = 0
    observation["compute"]["gpus"][0]["reported_processes"] = 0
    with s.manager.sessions.begin() as db:
        db.add(
            Node(
                id="node-a",
                agent_id="agent-a",
                hostname="fixture",
                agent_version="fixture",
                last_seq=1,
                observed_at=s.clock[0],
                received_at=s.clock[0],
                telemetry_at=s.clock[0],
                telemetry_received_at=s.clock[0],
                telemetry_seq=1,
                collector_status="ok",
                collector_health_at=s.clock[0],
            )
        )
        db.flush()
        db.add(
            NodeResource(
                node_id="node-a",
                seq=1,
                last_seq=1,
                observed_at=s.clock[0],
                received_at=s.clock[0],
                observation=observation,
            )
        )
        db.add(GpuDevice(node_id="node-a", present=True, **sample.model_dump()))
    source = VegaNodeActivity(settings, clock=lambda: s.clock[0])

    def read():
        with s.manager.sessions() as db:
            return source.read_in_transaction(db, NodeActivityQuery(node_id="node-a"))

    fact = read()
    assert fact.current and fact.gpus[0].state == "idle" and fact.sample_seq == 1
    observation["compute"]["gpus"][0]["reported_processes"] = 1
    observation["compute"]["reported_processes"] = 1
    with s.manager.sessions.begin() as db:
        db.get(NodeResource, "node-a").observation = observation
    assert read().gpus[0].state == "busy"
    observation["compute"]["observed_at"] = (s.clock[0] - timedelta(seconds=61)).isoformat()
    with s.manager.sessions.begin() as db:
        db.get(NodeResource, "node-a").observation = observation
    assert read().gpus[0].state == "unknown", "missing fresh process evidence cannot become idle"
    s.clock[0] += timedelta(seconds=61)
    fact = read()
    assert not fact.current and fact.gpus[0].state == "unknown"


def test_gpu_watch_migration_empty_roundtrip_and_nonempty_downgrade_is_refused(watches):
    from alembic import command
    from alembic.config import Config

    from aris.core.db import check_database

    s = watches
    command.downgrade(Config("alembic.ini"), "0081")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    check_database(s.manager.sessions.kw["bind"])
    request = create(s)
    with pytest.raises(RuntimeError, match="Retained GPU watches"):
        command.downgrade(Config("alembic.ini"), "0081")
    with s.manager.sessions() as db:
        assert db.get(GpuWatchRow, str(request.id)).state == "waiting"
