"""Signed direct chat, durable recovery, current-owner isolation and delivery ambiguity."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Condition
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from aris.apps.api.main import create_app
from aris.core.access.models import User
from aris.core.contracts import DomainError
from aris.core.db import SCHEMA_REVISION
from aris.intelligence.dialogue_lifecycle import CloseModelConversation
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_transport import ModelTransport
from aris.intelligence.workspace_budget_schemas import (
    SaveWorkspaceDailyBudget,
    WorkspaceDailyBudget,
)
from aris.interfaces.members.models import ModelPortal
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.assistant_contracts import BRIDGE_PREFIX
from aris.interfaces.slack.assistant_relay import SlackAssistantRelay
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.direct_contracts import DIRECT_ACTION, DirectControl, DirectMessage
from aris.interfaces.slack.direct_models import DirectConversation, DirectInput, DirectOutput
from aris.interfaces.slack.direct_runtime import DirectRuntime
from aris.interfaces.slack.direct_service import DirectService, DirectWork
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import chat
from tests.test_model_workspace import models as models
from tests.test_slack import SIGNING_SECRET, signed


def state(m):
    s = SimpleNamespace(
        m=m, calls=[], posts=[], ack=True, check_ack=False, delivery="ok", condition=Condition()
    )

    async def infer(request):
        assert not s.check_ack or s.ack
        with m.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(DirectInput)) > 0
            assert db.scalar(select(func.count()).select_from(ModelRunRow)) > 0
        s.calls.append(json.loads(request.content))
        return httpx.Response(
            200, json=chat("**Answer**\n\n| GPU | State |\n| --- | --- |\n| 0 | Busy |")
        )

    def post(request):
        assert not s.check_ack or s.ack
        body = json.loads(request.content)
        if s.delivery == "timeout":
            raise httpx.ReadTimeout("fixture outcome unknown")
        if s.delivery == "rate":
            return httpx.Response(429, headers={"Retry-After": "3"})
        with s.condition:
            s.posts.append(body)
            s.condition.notify_all()
        return httpx.Response(
            200,
            json={
                "ok": True,
                "channel": body["channel"],
                "ts": str(100 + len(s.posts)) + ".000001",
            },
        )

    s.client = httpx.AsyncClient(transport=httpx.MockTransport(infer))
    s.executor = ModelExecutor(m.service, FunctionalReadRuntime(()), ModelTransport(s.client))
    s.config = SlackSettings(
        _env_file=None,
        team_id="TDEMO",
        signing_secret=SIGNING_SECRET,
        bot_token="fixture-direct-token",
    )
    s.service = DirectService(
        m.service,
        team="TDEMO",
        users=("UMEMBER", m.actor.subject.external_id),
        portal_url="https://platform.example.test/#models",
    )
    s.runtime = DirectRuntime(s.service, s.executor, s.config, transport=httpx.MockTransport(post))
    return s


async def exercise(m, workflow):
    s = state(m)
    await s.executor.start()
    try:
        await workflow(s)
    finally:
        await s.executor.close()
        await s.client.aclose()


def receive(s, number, question="Root marker", **values):
    s.m.clock[0] += timedelta(milliseconds=1)
    return s.service.receive(
        DirectMessage(
            team_id="TDEMO",
            event_id="Ev" + str(number),
            user_id="UMEMBER",
            channel_id="DFIXTURE",
            text=question,
            ts=str(number) + ".000001",
            **values,
        )
    )


async def drain(s, maximum=40):
    for _ in range(maximum):
        if not await s.runtime.step():
            return
    raise AssertionError("Direct work did not reach an idle state")


def binding(s, thread=""):
    with s.m.manager.sessions() as db:
        return db.scalar(
            select(DirectConversation).where(
                DirectConversation.user_id == "UMEMBER", DirectConversation.thread_ts == thread
            )
        )


def control(s, action, *, version=None, **values):
    row = binding(s)
    s.m.clock[0] += timedelta(milliseconds=1)
    value = DirectControl(
        binding_id=UUID(row.id), version=version or row.version, action=action, **values
    )
    s.service.receive_control("TDEMO", "UMEMBER", "DFIXTURE", "", uuid4().hex, value)
    return value


def test_direct_conversation_replays_only_own_text_and_controls_start_new_context(models):
    async def run(s):
        s.service.accept_after = Decimal("1")
        assert not receive(s, 0, "Before activation")
        s.service.accept_after = Decimal("0")
        assert receive(s, 1)
        await drain(s)
        first = binding(s).conversation_id
        assert receive(s, 2, "Follow up")
        await drain(s)
        assert len(s.calls) == len(s.posts) == 2
        assert s.calls[-1]["messages"][0]["role"] == "system"
        assert any(message.get("content") == "Root marker" for message in s.calls[-1]["messages"])
        assert s.posts[-1]["blocks"][0]["type"] == "markdown"
        assert len(s.posts[-1]["blocks"]) == 1
        assert "fixture-model" not in json.dumps(s.posts[-1])
        assert "Sources and reservation suggestions" not in json.dumps(s.posts[-1])
        assert "| GPU |" in s.posts[-1]["blocks"][0]["text"]
        assert not s.posts[-1]["mrkdwn"] and not s.posts[-1]["unfurl_links"]
        assert receive(s, 2, "Follow up") is False
        await drain(s)
        assert len(s.calls) == 2
        control(s, "purpose", purpose="chat")
        await drain(s)
        receive(s, 3, "General question")
        await drain(s)
        assert "general conversation mode" in json.dumps(s.calls[-1])
        assert len(s.posts[-1]["blocks"]) == 1
        assert "tools" not in s.calls[-1] and binding(s).conversation_id != first
        assert not any(
            message.get("content") == "Root marker" for message in s.calls[-1]["messages"]
        )
        receive(s, 4, "Thread question", thread_ts="42.000001")
        await drain(s)
        assert s.posts[-1]["thread_ts"] == "42.000001"
        assert binding(s, "42.000001").conversation_id != binding(s).conversation_id
        with s.m.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 4
        s.m.service.save_daily_budget(
            s.m.actor,
            SaveWorkspaceDailyBudget(
                expected_version=0, settings=WorkspaceDailyBudget(daily_limit_tokens=1)
            ),
        )
        assert receive(s, 5, "A question after the daily threshold")
        await drain(s)
        assert len(s.calls) == 4 and len(s.posts[-1]["blocks"]) == 1
        assert "今日 Token 已达到阈值" in s.posts[-1]["text"]
        assert "actions" not in json.dumps(s.posts[-1])

    asyncio.run(exercise(models, run))


def test_portal_ended_direct_dialogue_starts_fresh_for_next_message_without_replaying_text(models):
    async def run(s):
        receive(s, 1, "Old private marker")
        await drain(s)
        original = binding(s)
        original_view = models.service.read_conversation(
            models.member_actor, UUID(original.conversation_id)
        )
        models.service.close_conversation(
            models.member_actor,
            CloseModelConversation(
                conversation_id=UUID(original.conversation_id), expected_version=1
            ),
        )
        receive(s, 2, "A fresh question")
        await drain(s)
        current = binding(s)
        assert current.conversation_id != original.conversation_id
        assert (
            current.connection_id == original.connection_id and current.purpose == original.purpose
        )
        assert current.version == original.version + 1
        assert len(s.calls) == len(s.posts) == 2 and len(s.posts[-1]["blocks"]) == 1
        assert not any(
            message.get("content") == "Old private marker" for message in s.calls[-1]["messages"]
        )
        assert not receive(s, 2, "A fresh question")
        await drain(s)
        assert len(s.calls) == 2
        retained = models.service.read_conversation(
            models.member_actor, UUID(original.conversation_id)
        )
        assert retained.runs == original_view.runs and not retained.can_continue
        models.service.close_conversation(
            models.member_actor,
            CloseModelConversation(
                conversation_id=UUID(current.conversation_id), expected_version=1
            ),
        )
        models.service.save_connection(
            models.actor,
            models.request.model_copy(
                update={
                    "expected_version": 1,
                    "configuration": models.request.configuration.model_copy(
                        update={"model": "different-model"}
                    ),
                }
            ),
        )
        receive(s, 3, "Do not silently switch this model")
        await drain(s)
        assert len(s.calls) == 2
        assert binding(s).conversation_id == current.conversation_id

    asyncio.run(exercise(models, run))


def test_model_choice_keeps_waiting_question_and_controls_are_owner_channel_and_version_bound(
    models,
):
    m = models
    m.service.save_connection(
        m.actor, m.request.model_copy(update={"connection_id": uuid4(), "label": "Second API"})
    )

    async def run(s):
        receive(s, 1)
        await drain(s)
        assert not s.calls and len(s.posts) == 1
        option = s.posts[0]["blocks"][1]["elements"][0]["options"][0]["value"]
        assert len(option) <= 150
        selected = DirectControl.model_validate_json(option)
        for user, channel in ((m.actor.subject.external_id, "DFIXTURE"), ("UMEMBER", "DOTHER")):
            with pytest.raises(DomainError) as denied:
                s.service.receive_control("TDEMO", user, channel, "", uuid4().hex, selected)
            assert denied.value.status == 404
        control(s, "model", connection_id=selected.connection_id)
        await drain(s)
        assert len(s.calls) == 1
        assert any(message.get("content") == "Root marker" for message in s.calls[-1]["messages"])
        old = selected.version
        control(s, "new", version=old)
        await drain(s)
        assert "earlier conversation" in s.posts[-1]["text"]
        assert len(s.calls) == 1
        control(s, "models")
        await drain(s)
        receive(s, 2, "Earlier waiting question")
        await drain(s)
        m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={"expected_version": m.connection.version, "enabled": False}
            ),
        )
        receive(s, 3, "Newer question")
        await drain(s)
        assert [body["messages"][-1]["content"] for body in s.calls[-2:]] == [
            "Earlier waiting question",
            "Newer question",
        ]

    asyncio.run(exercise(m, run))


def test_prepared_request_recovery_never_replays_inference_and_completed_answer_is_reused(models):
    async def run(s):
        receive(s, 1)
        work = s.service.next_work()
        assert isinstance(work, DirectWork)
        run, _ = s.m.service.submit(work.actor, work.request)
        s.service.bind_run(work, run)
        assert s.m.service.recover() == 1
        await drain(s)
        assert not s.calls and "interrupted" in s.posts[-1]["text"]
        receive(s, 2, "Second question")
        work = s.service.next_work()
        assert isinstance(work, DirectWork)
        run, _ = s.m.service.submit(work.actor, work.request)
        s.service.bind_run(work, run)
        s.executor.launch(work.actor, work.owner, run.id)
        await s.executor.wait(run.id)
        assert len(s.calls) == 1
        # Simulate loss after the answer was committed but before the interface saved its reply.
        await drain(s)
        assert len(s.calls) == 1 and len(s.posts) == 2
        with s.m.manager.sessions() as db:
            assert [
                row.state
                for row in db.scalars(select(DirectInput).order_by(DirectInput.created_at))
            ] == ["finished", "finished"]

    asyncio.run(exercise(models, run))


def test_delivery_unknown_is_terminal_known_rate_limit_retries_and_disabled_owner_never_receives(
    models,
):
    async def run(s):
        s.delivery = "timeout"
        receive(s, 1)
        await drain(s)
        with s.m.manager.sessions() as db:
            assert db.scalar(select(DirectOutput.state)) == "uncertain"
        s.delivery = "ok"
        assert s.service.recover() == 0
        await drain(s)
        assert not s.posts and len(s.calls) == 1
        s.delivery = "rate"
        receive(s, 2)
        await drain(s)
        assert len(s.calls) == 2 and not s.posts
        assert s.service.next_delivery_at() > s.m.clock[0]
        s.m.clock[0] += timedelta(seconds=4)
        s.delivery = "ok"
        await drain(s)
        assert len(s.calls) == 2 and len(s.posts) == 1
        receive(s, 3)
        assert await s.runtime.step()  # Model completion; reply is durable but not yet sent.
        with s.m.manager.sessions.begin() as db:
            db.execute(update(User).where(User.id == str(s.m.member)).values(status="suspended"))
        await drain(s)
        assert len(s.calls) == 3 and len(s.posts) == 1
        with s.m.manager.sessions() as db:
            assert (
                db.scalar(
                    select(DirectOutput.state).order_by(DirectOutput.available_at.desc()).limit(1)
                )
                == "failed"
            )

    asyncio.run(exercise(models, run))


def test_sending_recovery_is_uncertain_and_real_migration_refuses_to_drop_retained_messages(models):
    async def run(s):
        command.downgrade(Config("alembic.ini"), "0069")
        command.upgrade(Config("alembic.ini"), "head")
        command.check(Config("alembic.ini"))
        receive(s, 1)
        assert await s.runtime.step()
        delivery = s.service.claim_delivery()
        assert delivery is not None
        assert s.service.recover() == 1
        await drain(s)
        assert not s.posts and len(s.calls) == 1
        with pytest.raises(RuntimeError, match="Retained direct-message history"):
            command.downgrade(Config("alembic.ini"), "0069")
        with s.m.manager.sessions() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_REVISION
        steps = 0
        reached = asyncio.Event()
        original = s.runtime.step

        async def observed():
            nonlocal steps
            result = await original()
            steps += 1
            reached.set()
            return result

        s.runtime.step = observed
        await s.runtime.start()
        try:
            await asyncio.wait_for(reached.wait(), timeout=1)
            s.m.clock[0] += timedelta(days=1)
            await asyncio.sleep(0.02)
            assert steps == 1
            reached.clear()
            await s.runtime.wake()
            await asyncio.wait_for(reached.wait(), timeout=1)
            assert steps == 2
        finally:
            await s.runtime.close()

    asyncio.run(exercise(models, run))


def test_postgres_receipts_are_unique_and_model_selection_survives_a_full_waiting_queue(
    models, database_url
):
    if not database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL direct-message receipt concurrency")
    m = models
    m.service.save_connection(m.actor, m.request.model_copy(update={"connection_id": uuid4()}))

    async def run(s):
        for number in range(1, 17):
            receive(s, number)
        with pytest.raises(DomainError) as full:
            receive(s, 17)
        assert full.value.status == 503
        control(s, "model", connection_id=m.connection.id)
        await drain(s, maximum=100)
        assert len(s.calls) == 16
        message = DirectMessage(
            team_id="TDEMO",
            event_id="EvAtomic",
            user_id="UMEMBER",
            channel_id="DFIXTURE",
            text="Atomic message",
            ts="20.000001",
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: s.service.receive(message), range(4)))
        assert outcomes.count(True) == 1
        with pytest.raises(DomainError) as changed:
            s.service.receive(message.model_copy(update={"text": "Different message"}))
        assert changed.value.code == "CONFLICT"
        await drain(s)
        assert len(s.calls) == 17

    asyncio.run(exercise(m, run))


def test_signed_ingress_ack_is_fast_and_native_relay_preserves_original_signature(
    models, portal, settings, monkeypatch
):
    m = models
    s = state(m)
    s.check_ack = True
    s.ack = False
    settings_views = []
    _, graph, _, _ = portal
    gateway = SlackAssistant(
        m.service,
        s.executor,
        SimpleNamespace(open_modal=lambda trigger, view: settings_views.append(view)),
        team_id="TDEMO",
        user_ids=tuple(s.service.users),
        portal_url=s.service.portal_url,
        direct=s.runtime,
    )
    app = create_app(
        settings,
        s.config,
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
        model_workspace=ModelPortal(graph.portal.login, m.service, s.executor),
        slack_assistant=gateway,
    )

    class Probe:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            async def capture(message):
                await send(message)
                if message["type"] == "http.response.body":
                    s.ack = True

            await self.inner(scope, receive, capture)

    def event(number, **changes):
        return {
            "type": "event_callback",
            "team_id": "TDEMO",
            "event_id": "Ev" + str(number),
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "DFIXTURE",
                "user": "UMEMBER",
                "text": "Hello",
                "ts": str(number) + ".000001",
                **changes,
            },
        }

    def wait_posts(count):
        with s.condition:
            assert s.condition.wait_for(lambda: len(s.posts) >= count, timeout=5)

    forwarded = []
    with TestClient(Probe(app)) as local:

        def forward(self, body, timestamp, signature, kind, *, content_type):
            forwarded.append(body)
            result = local.post(
                BRIDGE_PREFIX + "/" + kind,
                content=body,
                headers={
                    "Content-Type": content_type,
                    "X-Slack-Request-Timestamp": timestamp,
                    "X-Slack-Signature": signature,
                },
            )
            from aris.interfaces.slack.schemas import SlackReply

            return SlackReply(result.json(), result.status_code)

        monkeypatch.setattr(SlackAssistantRelay, "forward", forward)
        native = create_app(
            settings, s.config.model_copy(update={"assistant_relay_url": "http://127.0.0.1:53387"})
        )
        with TestClient(native) as public:
            body = json.dumps(event(1)).encode()
            result = public.post(
                "/slack/events", content=body, headers=signed(body, "application/json")
            )
            assert result.status_code == 200 and result.json() == {"ok": True}
            wait_posts(1)
            assert forwarded == [body] and len(s.calls) == 1
            assert (
                public.post(
                    "/slack/events", content=body, headers=signed(body, "application/json")
                ).status_code
                == 200
            )
            assert (
                public.post(
                    "/slack/events", content=body + b" ", headers=signed(body, "application/json")
                ).status_code
                == 401
            )
            for number, changes in enumerate(
                ({"bot_id": "BSELF"}, {"subtype": "message_changed"}, {"user": "UOUTSIDE"}), 2
            ):
                raw = json.dumps(event(number, **changes)).encode()
                assert (
                    public.post(
                        "/slack/events", content=raw, headers=signed(raw, "application/json")
                    ).status_code
                    == 200
                )
            with m.manager.sessions() as db:
                assert db.scalar(select(func.count()).select_from(DirectInput)) == 1
            row = binding(s)
            value = DirectControl(
                binding_id=UUID(row.id), version=row.version, action="purpose", purpose="chat"
            ).model_dump_json(exclude_none=True, by_alias=True)
            raw = urlencode(
                {
                    "payload": json.dumps(
                        {
                            "type": "block_actions",
                            "team": {"id": "TDEMO"},
                            "user": {"id": "UMEMBER"},
                            "container": {"channel_id": "DFIXTURE", "message_ts": "101.000001"},
                            "message": {},
                            "actions": [
                                {
                                    "action_id": DIRECT_ACTION + ".purpose",
                                    "value": value,
                                    "action_ts": "101.000002",
                                }
                            ],
                        }
                    )
                }
            ).encode()
            assert (
                public.post(
                    "/slack/events",
                    content=raw,
                    headers=signed(raw, "application/x-www-form-urlencoded"),
                ).status_code
                == 200
            )
            wait_posts(2)
            assert "general conversation started" in s.posts[-1]["text"] and len(s.calls) == 1
            raw = urlencode(
                {
                    "team_id": "TDEMO",
                    "user_id": "UMEMBER",
                    "command": "/gpu",
                    "text": "settings",
                    "channel_id": "DFIXTURE",
                    "trigger_id": "fixture-settings",
                }
            ).encode()
            result = public.post(
                "/slack/commands",
                content=raw,
                headers=signed(raw, "application/x-www-form-urlencoded"),
            )
            assert result.status_code == 200 and forwarded[-1] == raw
            view = settings_views[-1]
            assert view["callback_id"] == "aris.direct.settings" and len(s.calls) == 1
            payload = {
                "type": "view_submission",
                "team": {"id": "TDEMO"},
                "user": {"id": "UMEMBER"},
                "view": {
                    **view,
                    "state": {
                        "values": {
                            "connection": {
                                "connection": {"selected_option": {"value": str(m.connection.id)}}
                            },
                            "purpose": {"purpose": {"selected_option": {"value": "chat"}}},
                            "fresh": {"fresh": {"selected_options": None}},
                        }
                    },
                },
            }
            raw = urlencode({"payload": json.dumps(payload)}).encode()
            for _ in range(2):
                result = public.post(
                    "/slack/events",
                    content=raw,
                    headers=signed(raw, "application/x-www-form-urlencoded"),
                )
                assert result.status_code == 200 and result.json()["response_action"] == "update"
                assert "Settings saved" in result.json()["view"]["blocks"][0]["text"]["text"]
            assert len(s.calls) == 1 and len(s.posts) == 2
            command = {
                "team_id": "TDEMO",
                "user_id": "UMEMBER",
                "command": "/gpu",
                "text": "new",
                "channel_id": "DFIXTURE",
                "trigger_id": "fixture-new-chat",
            }
            raw = urlencode(command).encode()
            before = binding(s)
            for _ in range(2):
                result = public.post(
                    "/slack/commands",
                    content=raw,
                    headers=signed(raw, "application/x-www-form-urlencoded"),
                )
                assert result.status_code == 200 and result.json()["response_type"] == "ephemeral"
                assert result.json()["text"].startswith("New conversation started.")
                assert forwarded[-1] == raw
                assert binding(s).version == before.version + 1
                assert (
                    binding(s).connection_id == before.connection_id
                    and binding(s).purpose == before.purpose
                )
            for change in ({"channel_id": "CGENERAL"}, {"text": "new extra"}, {"trigger_id": ""}):
                raw = urlencode({**command, **change}).encode()
                result = public.post(
                    "/slack/commands",
                    content=raw,
                    headers=signed(raw, "application/x-www-form-urlencoded"),
                )
                if change == {"trigger_id": ""}:
                    assert result.status_code == 422
                else:
                    assert result.status_code == 200 and "Use /gpu new" in result.json()["text"]
                assert binding(s).version == before.version + 1
            assert len(s.calls) == 1 and len(s.posts) == 2 and len(settings_views) == 1
            command.pop("trigger_id")
            raw = urlencode(command).encode()
            result = public.post(
                "/slack/commands",
                content=raw,
                headers=signed(raw, "application/x-www-form-urlencoded"),
            )
            assert (
                result.status_code == 200 and "Please run /gpu new again" in result.json()["text"]
            )
            assert binding(s).version == before.version + 1
            # /gpu stop traverses the same signed bridge and cancels only its captured run.
            assert local.portal is not None
            for _ in range(4):
                local.portal.call(s.executor._semaphore.acquire)

            async def admitted(event_id):
                for _ in range(100):

                    def find():
                        with m.manager.sessions() as db:
                            return db.scalar(
                                select(DirectInput.run_id).where(
                                    DirectInput.external_id == "e:" + event_id
                                )
                            )

                    value = await asyncio.to_thread(find)
                    if value:
                        return UUID(value)
                    await asyncio.sleep(0.01)
                raise AssertionError("Main question was not admitted")

            try:
                receive(s, 90, "Stop this pending answer")
                local.portal.call(s.runtime.wake)
                target = local.portal.call(admitted, "Ev90")
                stop_command = {**command, "text": "stop", "trigger_id": "fixture-stop"}
                stop_raw = urlencode(stop_command).encode()
                stopped = public.post(
                    "/slack/commands",
                    content=stop_raw,
                    headers=signed(stop_raw, "application/x-www-form-urlencoded"),
                )
                assert stopped.status_code == 200 and stopped.json()["text"] == "正在停止当前回答…"
                assert forwarded[-1] == stop_raw
                wait_posts(3)
                assert m.service.read_run(m.member_actor, target).state == "cancelled"
                assert "stopped" in s.posts[-1]["text"] and len(s.calls) == 1
                receive(s, 91, "Keep this later pending answer")
                local.portal.call(s.runtime.wake)
                later = local.portal.call(admitted, "Ev91")
                replay = public.post(
                    "/slack/commands",
                    content=stop_raw,
                    headers=signed(stop_raw, "application/x-www-form-urlencoded"),
                )
                assert replay.json() == stopped.json()
                assert m.service.read_run(m.member_actor, later).state == "pending"
            finally:
                for _ in range(4):
                    local.portal.call(s.executor._semaphore.release)
            wait_posts(4)
            assert (
                m.service.read_run(m.member_actor, later).state == "completed" and len(s.calls) == 2
            )
            for patch in ({"channel_id": "CGENERAL"}, {"text": "stop extra"}, {"trigger_id": None}):
                raw_stop = urlencode(
                    {
                        key: value
                        for key, value in (stop_command | patch).items()
                        if value is not None
                    }
                ).encode()
                result = public.post(
                    "/slack/commands",
                    content=raw_stop,
                    headers=signed(raw_stop, "application/x-www-form-urlencoded"),
                )
                assert result.status_code == 200 and "Use /gpu stop" in result.json()["text"]
            # An explicit finite explanation crosses the same signed relay after
            # durable receipt, and never replaces the ordinary chat binding.
            before_explanation = binding(s)
            explain_raw = urlencode(
                {
                    **command,
                    "text": "explain Explain these resources once",
                    "trigger_id": "fixture-joint-explanation",
                }
            ).encode()
            s.ack = False
            explained = public.post(
                "/slack/commands",
                content=explain_raw,
                headers=signed(explain_raw, "application/x-www-form-urlencoded"),
            )
            assert explained.status_code == 200 and forwarded[-1] == explain_raw
            assert explained.json()["text"].startswith("Received: Vega")
            wait_posts(5)
            assert len(s.calls) == 5 and len(s.posts[-1]["blocks"]) == 1
            assert binding(s).conversation_id == before_explanation.conversation_id
            assert binding(s).purpose == before_explanation.purpose == "chat"
            replayed = public.post(
                "/slack/commands",
                content=explain_raw,
                headers=signed(explain_raw, "application/x-www-form-urlencoded"),
            )
            assert replayed.json() == explained.json()
            assert len(s.calls) == 5 and len(s.posts) == 5
            assert (
                public.post(
                    "/slack/commands",
                    content=explain_raw + b" ",
                    headers=signed(explain_raw, "application/x-www-form-urlencoded"),
                ).status_code
                == 401
            )
            channel_raw = urlencode(
                {
                    **command,
                    "text": "explain Do not send this to a channel",
                    "channel_id": "CFIXTURE",
                    "trigger_id": "fixture-channel-explanation",
                }
            ).encode()
            channel_reply = public.post(
                "/slack/commands",
                content=channel_raw,
                headers=signed(channel_raw, "application/x-www-form-urlencoded"),
            )
            assert channel_reply.status_code == 200
            assert "Use /gpu explain" in channel_reply.json()["text"]
            assert len(s.calls) == 5 and len(s.posts) == 5
    asyncio.run(s.client.aclose())
