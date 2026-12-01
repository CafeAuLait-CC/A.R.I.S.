"""Explicit settings do not add controls or model calls to ordinary chat replies."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from aris.core.contracts import DomainError
from aris.interfaces.slack.direct_models import DirectConversation, DirectInput, DirectOutput
from aris.interfaces.slack.direct_repo import DirectRepository
from aris.interfaces.slack.direct_settings import (
    ChangeDirectSettings,
    NewDirectConversation,
    settings_view,
)
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import models as models
from tests.test_slack_direct import binding, drain, exercise, receive, state


def change(s, **values):
    current = s.service.settings("TDEMO", "UMEMBER", "DFIXTURE")
    return ChangeDirectSettings(
        **current.model_dump(exclude={"connection_id", "purpose"}),
        nonce=uuid4(),
        connection_id=s.m.connection.id,
        purpose="chat",
        **values,
    )


def test_settings_resume_waiting_question_and_reset_only_main_chat_context(models):
    m = models
    m.service.save_connection(
        m.actor, m.request.model_copy(update={"connection_id": uuid4(), "label": "Second API"})
    )

    async def run(s):
        receive(s, 1)
        await drain(s)
        assert not s.calls and binding(s).conversation_id is None
        current = s.service.settings("TDEMO", "UMEMBER", "DFIXTURE")
        before = len(s.posts)
        view = settings_view(current, m.service.workspace(m.member_actor).connections)
        assert len(view["private_metadata"]) < 3000 and len(view["blocks"]) == 4
        request = change(s)
        s.service.change_settings("TDEMO", "UMEMBER", request)
        s.service.change_settings("TDEMO", "UMEMBER", request)
        assert len(s.posts) == before and not s.calls
        await drain(s)
        assert len(s.calls) == 1 and s.calls[0].get("tools", []) == []
        assert any(message.get("content") == "Root marker" for message in s.calls[0]["messages"])
        assert s.posts[-1]["blocks"] == [
            {"type": "markdown", "text": s.posts[-1]["blocks"][0]["text"]}
        ]
        original = binding(s).conversation_id
        receive(s, 2, "Thread marker", thread_ts="123.000001")
        await drain(s)
        thread = binding(s, "123.000001")
        reset = change(s, new_conversation=True)
        s.service.change_settings("TDEMO", "UMEMBER", reset)
        assert (
            binding(s).conversation_id is None
            and binding(s, "123.000001").version == thread.version
        )
        assert m.service.read_conversation(m.member_actor, UUID(original)).runs
        receive(s, 3, "Fresh main marker")
        await drain(s)
        assert not any(
            message.get("content") == "Root marker" for message in s.calls[-1]["messages"]
        )

    asyncio.run(exercise(m, run))


def test_settings_reject_cross_owner_channel_busy_model_and_stale_form(models):
    async def run(s):
        request = change(s)
        for user, edited in (
            (s.m.actor.subject.external_id, request),
            ("UMEMBER", request.model_copy(update={"channel_id": "DOTHER"})),
        ):
            with pytest.raises(DomainError) as denied:
                s.service.change_settings("TDEMO", user, edited)
            assert denied.value.status == 404
        with pytest.raises(DomainError):
            s.service.change_settings(
                "TDEMO", "UMEMBER", request.model_copy(update={"connection_id": uuid4()})
            )
        receive(s, 1)
        with pytest.raises(DomainError) as busy:
            s.service.change_settings("TDEMO", "UMEMBER", request)
        assert busy.value.code == "MODEL_BUSY"
        await drain(s)
        request = change(s)
        s.service.change_settings("TDEMO", "UMEMBER", request)
        with pytest.raises(DomainError) as conflict:
            s.service.change_settings(
                "TDEMO",
                "UMEMBER",
                request.model_copy(update={"nonce": uuid4(), "purpose": "resources"}),
            )
        assert conflict.value.status == 409
        with pytest.raises(DomainError):
            s.service.change_settings(
                "TDEMO", "UMEMBER", request.model_copy(update={"purpose": "resources"})
            )
        with s.m.manager.sessions() as db:
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(DirectInput)
                    .where(DirectInput.external_id.like("s:%"))
                )
                == 1
            )
        assert len(s.calls) == len(s.posts) == 1

    asyncio.run(exercise(models, run))


def test_new_chat_discards_only_waiting_main_questions_and_replays_do_not_reset_later_context(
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
        request = NewDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
        before = len(s.posts)
        assert s.service.new_conversation("TDEMO", "UMEMBER", request)
        version = binding(s).version
        assert not s.service.new_conversation("TDEMO", "UMEMBER", request)
        assert binding(s).version == version and len(s.posts) == before and not s.calls
        with m.manager.sessions() as db:
            assert not db.scalar(select(DirectInput.id).where(DirectInput.state == "waiting_model"))
        s.service.change_settings("TDEMO", "UMEMBER", change(s))
        await drain(s)
        assert not s.calls
        receive(s, 2, "Fresh main question")
        await drain(s)
        old = binding(s).conversation_id
        assert len(s.calls) == 1 and not any(
            row.get("content") == "Root marker" for row in s.calls[-1]["messages"]
        )
        receive(s, 3, "Thread waiting marker", thread_ts="123.000001")
        await drain(s)
        thread = binding(s, "123.000001")
        props = (binding(s).connection_id, binding(s).purpose)
        s.service.new_conversation(
            "TDEMO", "UMEMBER", request.model_copy(update={"nonce": uuid4()})
        )
        assert (binding(s).connection_id, binding(s).purpose) == props
        assert binding(s, "123.000001").version == thread.version
        assert m.service.read_conversation(m.member_actor, UUID(old)).runs
        receive(s, 4, "Another fresh question")
        await drain(s)
        current = binding(s)
        assert not s.service.new_conversation("TDEMO", "UMEMBER", request)
        assert (binding(s).version, binding(s).conversation_id) == (
            current.version,
            current.conversation_id,
        )
        assert len(s.calls) == 2 and not any(
            row.get("content") == "Fresh main question" for row in s.calls[-1]["messages"]
        )
        assert len(s.posts[-1]["blocks"]) == 1

    asyncio.run(exercise(m, run))


def test_new_chat_blocks_queued_or_undelivered_replies_without_requiring_an_available_model(models):
    async def run(s):
        request = NewDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
        receive(s, 1)
        version = binding(s).version
        with pytest.raises(DomainError) as queued:
            s.service.new_conversation("TDEMO", "UMEMBER", request)
        assert queued.value.code == "MODEL_BUSY" and binding(s).version == version
        await drain(s)
        version = binding(s).version
        for state_name in ("ready", "sending"):
            with s.m.manager.sessions.begin() as db:
                db.execute(update(DirectOutput).values(state=state_name))
            with pytest.raises(DomainError) as pending:
                s.service.new_conversation("TDEMO", "UMEMBER", request)
            assert pending.value.code == "MODEL_BUSY" and binding(s).version == version
        with s.m.manager.sessions.begin() as db:
            db.execute(update(DirectOutput).values(state="delivered"))
        assert s.service.new_conversation("TDEMO", "UMEMBER", request)
        version = binding(s).version
        for team, user, value, code in (
            ("TOTHER", "UMEMBER", request, "PERMISSION_DENIED"),
            ("TDEMO", "UOUTSIDE", request, "PERMISSION_DENIED"),
            ("TDEMO", "UMEMBER", request.model_copy(update={"channel_id": "DOTHER"}), "CONFLICT"),
        ):
            with pytest.raises(DomainError) as denied:
                s.service.new_conversation(team, user, value)
            assert denied.value.code == code
            assert binding(s).version == version
        s.m.service.save_connection(
            s.m.actor,
            s.m.request.model_copy(
                update={"expected_version": 1, "credential": None, "enabled": False}
            ),
        )
        assert s.service.new_conversation(
            "TDEMO", "UMEMBER", request.model_copy(update={"nonce": uuid4()})
        )
        assert len(s.calls) == len(s.posts) == 1

    asyncio.run(exercise(models, run))


def test_postgres_reset_prevents_a_previously_loaded_waiting_question_from_starting(
    models, monkeypatch
):
    if models.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL input and binding snapshots")
    m = models
    m.service.save_connection(
        m.actor, m.request.model_copy(update={"connection_id": uuid4(), "label": "Second API"})
    )

    async def run(s):
        receive(s, 1)
        await drain(s)
        with m.manager.sessions.begin() as db:
            row = db.get(DirectConversation, binding(s).id)
            row.connection_id = str(m.connection.id)
        entered, release = Event(), Event()
        original = DirectRepository.binding

        def paused(repo, id):
            if not entered.is_set():
                entered.set()
                assert release.wait(4)
            return original(repo, id)

        monkeypatch.setattr(DirectRepository, "binding", paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(s.service.next_work)
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                s.service.new_conversation(
                    "TDEMO", "UMEMBER", NewDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
                )
            finally:
                release.set()
            assert await asyncio.to_thread(future.result, 3) is True
        assert not s.calls
        with m.manager.sessions() as db:
            assert not db.scalar(select(DirectInput.id).where(DirectInput.state != "finished"))
        await drain(s)
        assert not s.calls

    asyncio.run(exercise(m, run))


def test_postgres_two_settings_windows_keep_one_versioned_change(models):
    if models.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL binding row lock")
    s = state(models)
    try:
        first = change(s, new_conversation=True)
        barrier = Barrier(2)

        def apply(nonce):
            barrier.wait()
            try:
                s.service.change_settings(
                    "TDEMO", "UMEMBER", first.model_copy(update={"nonce": nonce})
                )
                return "saved"
            except DomainError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(apply, (uuid4(), uuid4())))
        assert sorted(results) == ["CONFLICT", "saved"]
        assert binding(s).version == first.expected_version + 1
        with models.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(DirectInput)) == 1
        assert not s.calls and not s.posts
        reset = NewDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
        barrier = Barrier(2)

        def repeat(_):
            barrier.wait()
            return s.service.new_conversation("TDEMO", "UMEMBER", reset)

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(repeat, range(2))) == [False, True]
        assert binding(s).version == first.expected_version + 2
    finally:
        asyncio.run(s.client.aclose())
