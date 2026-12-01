"""Slow-answer feedback changes one owned bot message, without retrying inference."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, update

from aris.core.access.models import User
from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_transport import ModelTransport
from aris.interfaces.slack.direct_models import DirectOutput
from aris.interfaces.slack.direct_runtime import DirectRuntime
from aris.interfaces.slack.message_transport import update_message_payload
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import chat
from tests.test_model_workspace import models as models
from tests.test_slack_direct import drain, exercise, receive, state

__all__ = ["models", "members"]


@asynccontextmanager
async def slow(m, failure=None):
    s = state(m)
    await s.client.aclose()
    s.release, s.observed = asyncio.Event(), asyncio.Event()
    s.requests = []
    loop = asyncio.get_running_loop()

    async def infer(request):
        s.calls.append(json.loads(request.content))
        await s.release.wait()
        return (
            httpx.Response(400, json={"error": {"message": "Synthetic failure"}})
            if failure == "model"
            else httpx.Response(200, json=chat("**Hello**"))
        )

    def slack(request):
        body = json.loads(request.content)
        s.requests.append((request.url.path, body))
        if body["text"] == "正在思考…":
            loop.call_soon_threadsafe(s.observed.set)
            if failure == "rate":
                return httpx.Response(429, headers={"Retry-After": "3"})
            if failure == "timeout":
                raise httpx.ReadTimeout("Synthetic unknown progress send")
        return httpx.Response(
            200, json={"ok": True, "channel": body["channel"], "ts": body.get("ts", "900.000001")}
        )

    s.client = httpx.AsyncClient(transport=httpx.MockTransport(infer))
    s.executor = ModelExecutor(m.service, FunctionalReadRuntime(()), ModelTransport(s.client))
    s.runtime = DirectRuntime(
        s.service,
        s.executor,
        s.config,
        transport=httpx.MockTransport(slack),
        progress_after_seconds=0.01,
    )
    if failure == "progress_store":

        def unavailable(work):
            loop.call_soon_threadsafe(s.observed.set)
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Synthetic progress failure", 503)

        s.service.progress_delivery = unavailable
    await s.executor.start()
    try:
        yield s
    finally:
        s.release.set()
        await s.executor.close()
        await s.client.aclose()


def test_fast_answer_has_no_progress_message_or_extra_output(models):
    async def run(s):
        s.runtime.progress_after_seconds = 5
        receive(s, 1)
        await drain(s)
        assert len(s.calls) == len(s.posts) == 1
        assert len(s.posts[0]["blocks"]) == 1
        with s.m.manager.sessions() as db:
            assert not list(db.scalars(select(DirectOutput).where(DirectOutput.kind == "progress")))

    asyncio.run(exercise(models, run))


@pytest.mark.parametrize("thread", ["", "42.000001"])
def test_slow_answer_updates_only_its_receipted_message_and_keeps_final_body_plain(models, thread):
    async def run():
        async with slow(models) as s:
            assert receive(s, 1, thread_ts=thread)
            task = asyncio.create_task(s.runtime.step())
            try:
                await asyncio.wait_for(s.observed.wait(), 5)
                assert not task.done() and len(s.calls) == 1
                assert len(s.requests) == 1 and s.requests[0][0] == "/api/chat.postMessage"
                progress = s.requests[0][1]
                assert progress["text"] == "正在思考…" and len(progress["blocks"]) == 1
                assert progress.get("thread_ts", "") == thread
                assert not receive(s, 1, thread_ts=thread)
            finally:
                s.release.set()
                await asyncio.wait_for(task, 5)
            await drain(s)
            assert [path for path, _ in s.requests] == ["/api/chat.postMessage", "/api/chat.update"]
            answer = s.requests[-1][1]
            assert answer["channel"] == "DFIXTURE" and answer["ts"] == "900.000001"
            assert "thread_ts" not in answer and answer["attachments"] == []
            assert answer["blocks"] == [{"type": "markdown", "text": "**Hello**"}]
            with s.m.manager.sessions() as db:
                rows = list(db.scalars(select(DirectOutput)))
                assert len(rows) == 2 and all(
                    row.state == "delivered" and row.message_ts == "900.000001" for row in rows
                )
                saved = next(row for row in rows if row.kind == "answer")
                assert "ts" not in json.loads(saved.body), (
                    "immutable answer body remains independent of transport routing"
                )
            await drain(s)
            assert len(s.calls) == 1 and len(s.requests) == 2

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["rate", "timeout", "model", "progress_store"])
def test_progress_failure_does_not_cancel_inference_or_send_late_placeholders(models, failure):
    async def run():
        async with slow(models, failure) as s:
            receive(s, 1)
            task = asyncio.create_task(s.runtime.step())
            try:
                await asyncio.wait_for(s.observed.wait(), 5)
            finally:
                s.release.set()
                await asyncio.wait_for(task, 5)
            await drain(s)
            assert len(s.calls) == 1
            expected_last = "/api/chat.update" if failure == "model" else "/api/chat.postMessage"
            assert s.requests[-1][0] == expected_last and s.requests[-1][1]["text"] != "正在思考…"
            with s.m.manager.sessions() as db:
                rows = list(db.scalars(select(DirectOutput)))
                progress = next((row for row in rows if row.kind == "progress"), None)
                assert next(row for row in rows if row.kind == "answer").state == "delivered"
                if failure == "rate":
                    assert (
                        progress.state == "failed" and progress.error_code == "SLACK_RATE_LIMITED"
                    )
                elif failure == "timeout":
                    assert progress.state == "uncertain"
                elif failure == "progress_store":
                    assert progress is None
            before = len(s.requests)
            assert s.service.recover() == 0
            await drain(s)
            assert (
                len(s.requests) == before
                and len(s.calls) == 1
                and s.service.next_delivery_at() is None
            )

    asyncio.run(run())


def test_update_target_and_current_owner_are_rechecked_before_delivery_and_recovery_stops_retry(
    models,
):
    async def run():
        async with slow(models) as s:
            receive(s, 1)
            task = asyncio.create_task(s.runtime.step())
            try:
                await asyncio.wait_for(s.observed.wait(), 5)
            finally:
                s.release.set()
                await asyncio.wait_for(task, 5)
            delivery = s.service.claim_delivery()
            assert delivery.update_ts == "900.000001"
            with pytest.raises(DomainError) as forged:
                s.service.authorize_delivery(replace(delivery, update_ts="901.000001"))
            assert forged.value.status == 403
            s.service.authorize_delivery(delivery)
            with models.manager.sessions.begin() as db:
                db.execute(
                    update(User).where(User.id == str(models.member)).values(status="suspended")
                )
            with pytest.raises(DomainError) as revoked:
                s.service.authorize_delivery(delivery)
            assert revoked.value.status == 403
            assert s.service.recover() == 1
            await drain(s)
            assert [path for path, _ in s.requests] == ["/api/chat.postMessage"] and len(
                s.calls
            ) == 1
            with models.manager.sessions() as db:
                assert (
                    db.scalar(select(DirectOutput.state).where(DirectOutput.kind == "answer"))
                    == "uncertain"
                )

    asyncio.run(run())


def test_update_transport_binds_exact_channel_timestamp_and_preserves_uncertainty():
    config = SimpleNamespace(
        bot_token=SimpleNamespace(get_secret_value=lambda: "fixture-token"), team_id="TDEMO"
    )
    body = {
        "channel": "DFIXTURE",
        "text": "Hello",
        "blocks": [{"type": "markdown", "text": "Hello"}],
        "thread_ts": "42.000001",
        "unfurl_links": False,
    }
    seen = []

    def respond(request):
        value = json.loads(request.content)
        seen.append(value)
        assert request.url.path == "/api/chat.update" and value["ts"] == "900.000001"
        assert "thread_ts" not in value and "unfurl_links" not in value
        return httpx.Response(200, json={"ok": True, "channel": "DFIXTURE", "ts": "901.000001"})

    with pytest.raises(NotificationDeliveryError) as wrong:
        update_message_payload(
            config,
            body,
            message_ts="900.000001",
            expected_channel="DFIXTURE",
            transport=httpx.MockTransport(respond),
        )
    assert wrong.value.outcome_unknown and not wrong.value.retryable and len(seen) == 1
    with pytest.raises(NotificationDeliveryError) as invalid:
        update_message_payload(
            config,
            body,
            message_ts="900.000001",
            expected_channel="DOTHER",
            transport=httpx.MockTransport(respond),
        )
    assert not invalid.value.outcome_unknown and len(seen) == 1
