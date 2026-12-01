"""Explicit settings do not add controls or model calls to ordinary chat replies."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from aris.core.contracts import DomainError
from aris.interfaces.slack.direct_models import DirectInput
from aris.interfaces.slack.direct_settings import ChangeDirectSettings, settings_view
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
    finally:
        asyncio.run(s.client.aclose())
