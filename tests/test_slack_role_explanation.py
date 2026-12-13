"""An explicit one-off DM explanation preserves ordinary context and durable boundaries."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select, update

from aris.core.access.models import User
from aris.core.contracts import DomainError
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.assistant_contracts import assistant_command
from aris.interfaces.slack.direct_contracts import DirectExplanation
from aris.interfaces.slack.direct_models import DirectInput
from aris.interfaces.slack.direct_service import DirectWork
from aris.interfaces.slack.direct_settings import StopDirectConversation
from aris.interfaces.slack.schemas import SlashCommand
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import models as models
from tests.test_slack_direct import binding, control, drain, exercise, receive

__all__ = ["models", "members"]


def question(**changes):
    return DirectExplanation(
        channel_id="DFIXTURE", nonce=uuid4(), prompt="Joint question", **changes
    )


def accept(s, request):
    return s.service.receive_explanation("TDEMO", "UMEMBER", request)


def test_one_off_three_roles_preserve_main_chat_and_have_one_plain_reply(models):
    async def run(s):
        receive(s, 1, "Original chat marker")
        await drain(s)
        original = binding(s)
        request = question()
        assert accept(s, request) and not accept(s, request)
        await drain(s)
        assert len(s.calls) == 4 and len(s.posts) == 2
        current = binding(s)
        assert (current.conversation_id, current.purpose, current.version) == (
            original.conversation_id,
            original.purpose,
            original.version,
        )
        with s.m.manager.sessions() as db:
            item = db.scalar(
                select(DirectInput).where(DirectInput.external_id == "r:" + str(request.nonce))
            )
            saved = s.m.service.read_run(s.m.member_actor, UUID(item.run_id))
        assert saved.state == "completed" and str(saved.conversation_id) != original.conversation_id
        assert tuple(step.role for step in saved.role_dialogue.responses) == (
            "vega",
            "lyra",
            "nova",
        )
        assert [row.totals.attempts for row in saved.role_usage] == [1, 1, 1]
        assert all("Original chat marker" not in json.dumps(call) for call in s.calls[1:])
        assert len(s.posts[-1]["blocks"]) == 1 and s.posts[-1]["blocks"][0]["text"] == saved.answer
        receive(s, 2, "Continue the ordinary chat")
        await drain(s)
        assert binding(s).conversation_id == original.conversation_id
        assert "Original chat marker" in json.dumps(s.calls[-1])
        assert "Joint question" not in json.dumps(s.calls[-1])
        assert not accept(s, request)
        await drain(s)
        assert len(s.calls) == 5

    asyncio.run(exercise(models, run))


def test_waiting_model_preserves_explanation_and_rejects_mutated_or_reassigned_receipt(models):
    async def run(s):
        s.m.service.save_connection(
            s.m.actor, s.m.request.model_copy(update={"connection_id": uuid4()})
        )
        request = question()
        assert accept(s, request)
        assert s.service.next_work() is True
        assert not s.calls
        with pytest.raises(DomainError) as changed:
            accept(s, request.model_copy(update={"prompt": "Different question"}))
        assert changed.value.code == "CONFLICT"
        control(s, "model", connection_id=s.m.connection.id)
        await drain(s)
        assert len(s.calls) == 3 and binding(s).conversation_id is None
        with s.m.manager.sessions.begin() as db:
            db.execute(update(User).where(User.id == str(s.m.member)).values(status="suspended"))
        with pytest.raises(DomainError):
            accept(s, request)

    asyncio.run(exercise(models, run))


@pytest.mark.parametrize("phase", ["queued", "prepared"])
def test_stop_one_off_work_keeps_the_existing_conversation(models, phase):
    async def run(s):
        receive(s, 1)
        await drain(s)
        original = binding(s).conversation_id
        accept(s, question())
        if phase == "prepared":
            assert isinstance(s.service.next_work(), DirectWork)
        result = s.service.stop_questions(
            "TDEMO", "UMEMBER", StopDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
        )
        assert result.stopped_waiting == 1 and not result.run_ids
        await drain(s)
        assert len(s.calls) == 1 and binding(s).conversation_id == original
        receive(s, 2)
        await drain(s)
        assert len(s.calls) == 2 and binding(s).conversation_id == original

    asyncio.run(exercise(models, run))


def test_restart_retains_two_role_answers_and_never_reinfers_or_rebinds_main_chat(models):
    async def run(s):
        receive(s, 1)
        await drain(s)
        original = binding(s).conversation_id
        accept(s, question())
        work = s.service.next_work()
        assert isinstance(work, DirectWork)
        run, _ = s.m.service.submit(work.actor, work.request)
        assert s.service.bind_run(work, run)
        s.m.service.claim(work.actor, run.id)
        body = ModelRequest(
            instructions="Synthetic role answer",
            messages=(ModelMessage(role="user", text="Question"),),
        )
        for ordinal, role in enumerate(("vega", "lyra"), 1):
            attempt = s.m.service.begin_invocation(work.actor, run.id, ordinal, body)
            s.m.service.finish_invocation(attempt, ModelResult(outcome="completed", text=role))
            s.m.service.complete_role_explanation(
                work.actor, run.id, attempt, role, expected_owner=work.owner
            )
        s.m.service.begin_invocation(work.actor, run.id, 3, body)
        assert s.m.service.recover() == 1
        await drain(s)
        assert len(s.calls) == 1 and binding(s).conversation_id == original
        saved = s.m.service.read_run(work.actor, run.id)
        assert saved.state == "interrupted" and len(saved.role_dialogue.responses) == 2
        assert saved.role_usage[-1].totals.interrupted == 1
        assert len(s.posts[-1]["blocks"]) == 1

    asyncio.run(exercise(models, run))


def test_command_is_dm_only_and_defers_all_model_and_slack_io_until_ack(models):
    async def run(s):
        opened = []
        gateway = SlackAssistant(
            s.m.service,
            s.executor,
            SimpleNamespace(open_modal=lambda *a: opened.append(a)),
            team_id="TDEMO",
            user_ids=tuple(s.service.users),
            portal_url=s.service.portal_url,
            direct=s.runtime,
        )
        request = SlashCommand(
            team_id="TDEMO",
            user_id="UMEMBER",
            channel_id="DFIXTURE",
            command="/gpu",
            text="explain Joint question",
            trigger_id=SecretStr("synthetic-trigger"),
        )
        assert assistant_command("/gpu", request.text)
        assert not assistant_command("/other", request.text)
        for changes in (
            {"channel_id": "CFIXTURE"},
            {"channel_id": None},
            {"text": "explain"},
            {"trigger_id": None},
        ):
            reply = gateway.command(request.model_copy(update=changes), "fixture-help", 0)
            assert reply.after_ack is None and "Use /gpu explain" in reply.payload["text"]
        with s.m.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(DirectInput)) == 0
        reply = gateway.command(request, "fixture-accept", 0)
        duplicate = gateway.command(request, "fixture-retry", 0)
        assert reply.after_ack and duplicate.after_ack
        assert not s.calls and not s.posts and not opened
        await drain(s)
        assert len(s.calls) == 3 and len(s.posts) == 1
        assert "synthetic-trigger" not in s.posts[0]["text"]
        with s.m.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(DirectInput)) == 1
            assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 1
        with pytest.raises(DomainError):
            gateway.command(request.model_copy(update={"user_id": "UOUTSIDE"}), "fixture-denied", 0)
        with pytest.raises(ValidationError):
            DirectExplanation(channel_id="CFIXTURE", nonce=uuid4(), prompt="No channel output")

    asyncio.run(exercise(models, run))


def test_postgres_duplicate_explanation_inputs_commit_one_receipt_and_one_run(models):
    m = models
    if m.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Native concurrent inbox receipt requires PostgreSQL")

    async def run(s):
        request, gate = question(), Barrier(2)

        def send():
            gate.wait(timeout=5)
            return accept(s, request)

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(lambda _: send(), range(2))) == [False, True]
        await drain(s)
        assert len(s.calls) == 3 and len(s.posts) == 1
        with s.m.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(DirectInput)) == 1
            assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 1

    asyncio.run(exercise(m, run))
