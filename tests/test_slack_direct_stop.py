"""Main-chat stopping fences old receipts, queued work and the model admission boundary."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from aris.core.contracts import DomainError
from aris.intelligence.model_records import ModelRunRow
from aris.interfaces.slack.direct_models import DirectInput
from aris.interfaces.slack.direct_service import DirectWork
from aris.interfaces.slack.direct_settings import StopDirectConversation
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import models as models
from tests.test_slack_direct import binding, drain, exercise, receive
from tests.test_slack_direct_progress import slow


@pytest.mark.parametrize("phase", ("empty", "queued", "waiting_model", "prepared"))
def test_stop_ends_only_old_main_questions_and_replay_keeps_later_questions(models, phase):
    async def run(s):
        if phase == "waiting_model":
            s.m.service.save_connection(
                s.m.actor, s.m.request.model_copy(update={"connection_id": uuid4()})
            )
        if phase != "empty":
            receive(s, 1)
        if phase == "queued":
            for index in range(3, 14):
                receive(s, index)
        if phase in {"waiting_model", "prepared"}:
            work = s.service.next_work()
            assert (isinstance(work, DirectWork)) == (phase == "prepared")
        command = StopDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
        stopped = s.service.stop_questions("TDEMO", "UMEMBER", command)
        expected = 12 if phase == "queued" else int(phase != "empty")
        assert not stopped.run_ids and stopped.stopped_waiting == expected
        await drain(s)
        assert not s.calls and not s.posts
        version = binding(s).version
        receive(s, 2, "Later retained question")
        assert s.service.stop_questions("TDEMO", "UMEMBER", command) == stopped
        assert binding(s).version == version
        with s.m.manager.sessions() as db:
            row = db.scalar(select(DirectInput).where(DirectInput.external_id == "e:Ev2"))
            assert row.state == "queued"
        with pytest.raises(DomainError) as denied:
            s.service.stop_questions("OTHER", "UMEMBER", command)
        assert denied.value.status == 403
        with pytest.raises(DomainError):
            s.service.stop_questions("TDEMO", "UNOTENABLED", command)

    asyncio.run(exercise(models, run))


@pytest.mark.parametrize("admitted", (False, True))
def test_stop_between_preparation_and_binding_cancels_admission_without_inference(models, admitted):
    async def run(s):
        receive(s, 1)
        work = s.service.next_work()
        assert isinstance(work, DirectWork)
        original = s.m.service.submit

        def stop():
            stopped = s.service.stop_questions(
                "TDEMO", "UMEMBER", StopDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
            )
            assert stopped.stopped_waiting == 1 and not stopped.run_ids

        def submit(*args, **kwargs):
            result = original(*args, **kwargs)
            stop()
            return result

        if admitted:
            s.m.service.submit = submit
        else:
            stop()
        await s.runtime._answer(work)
        s.m.service.submit = original
        assert not s.calls and not s.posts
        assert s.m.service.workspace(s.m.member_actor).active_run is None
        with s.m.manager.sessions() as db:
            rows = list(db.scalars(select(ModelRunRow)))
            assert len(rows) == 1 and rows[0].state == "cancelled"
        receive(s, 2, "A new question after stop")
        await drain(s)
        assert len(s.calls) == len(s.posts) == 1

    asyncio.run(exercise(models, run))


@pytest.mark.parametrize("thread", ("", "42.000001"))
def test_stop_updates_known_progress_receipt_and_never_stops_thread_work(models, thread):
    async def run():
        async with slow(models) as s:
            receive(s, 1, thread_ts=thread)
            task = asyncio.create_task(s.runtime.step())
            try:
                await asyncio.wait_for(s.observed.wait(), 5)
                stopped = s.service.stop_questions(
                    "TDEMO", "UMEMBER", StopDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
                )
                if thread:
                    assert not stopped.run_ids and not stopped.stopped_waiting
                    assert not task.done()
                    s.release.set()
                else:
                    assert len(stopped.run_ids) == 1 and not stopped.stopped_waiting
                    await s.executor.cancel(s.m.member_actor, stopped.run_ids[0])
                await asyncio.wait_for(task, 5)
                await drain(s)
                assert [path for path, _ in s.requests] == [
                    "/api/chat.postMessage",
                    "/api/chat.update",
                ]
                assert s.requests[-1][1]["ts"] == "900.000001"
                assert len(s.calls) == 1
                if thread:
                    assert s.requests[-1][1]["text"] == "**Hello**"
                else:
                    assert "stopped" in s.requests[-1][1]["text"]
                    assert s.requests[-1][1]["blocks"] == [
                        {"type": "markdown", "text": s.requests[-1][1]["text"]}
                    ]
                    assert (
                        s.m.service.read_run(s.m.member_actor, UUID(str(stopped.run_ids[0]))).state
                        == "cancelled"
                    )
            finally:
                s.release.set()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_postgres_duplicate_stop_commands_change_one_binding_only_once(models):
    if models.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL main-chat binding lock")

    async def run(s):
        receive(s, 1)
        before = binding(s).version
        command = StopDirectConversation(channel_id="DFIXTURE", nonce=uuid4())
        barrier = Barrier(2)

        def stop(_):
            barrier.wait(timeout=5)
            return s.service.stop_questions("TDEMO", "UMEMBER", command)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = tuple(pool.map(stop, range(2)))
        assert first == second and first.stopped_waiting == 1
        assert binding(s).version == before + 1
        with s.m.manager.sessions() as db:
            assert len(list(db.scalars(select(DirectInput)))) == 2
        assert not s.calls and not s.posts

    asyncio.run(exercise(models, run))
