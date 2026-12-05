"""Model workspace persistence, current access and no-retry execution boundaries."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from pydantic import BaseModel, SecretStr
from sqlalchemy import select, text

from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.db import SCHEMA_REVISION
from aris.intelligence.chatgpt_local import ChatGPTLocal
from aris.intelligence.credential_vault import CredentialUnavailable, PrivateModelVault
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_records import ModelInvocationRow, ModelRunRow
from aris.intelligence.model_schemas import ModelConnection, ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_transport import ModelTransport
from aris.intelligence.model_usage import ModelBudget, ModelUsageTotals
from aris.intelligence.model_workspace_schemas import (
    AskModel,
    SaveModelConnection,
    SavePersonalChatGPT,
)
from tests.test_chatgpt_oauth import OAuthFixture
from tests.test_chatgpt_oauth import signing_key as signing_key
from tests.test_member_portal_core import members as members
from tests.test_member_portal_core import register


@pytest.fixture
def models(members, tmp_path):
    manager, admin, subject, clock = members
    member = register(manager, admin)
    actor = ExternalCommandActor(subject=subject, request_id="model-admin")
    member_actor = ExternalCommandActor(
        subject=ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER"),
        request_id="model-member",
    )
    service = ModelWorkspaceService(
        manager.sessions,
        manager.administration.namespace,
        PrivateModelVault(tmp_path / "models", create=True),
        clock=lambda: clock[0],
    )
    request = SaveModelConnection(
        connection_id=uuid4(),
        expected_version=0,
        label="Fixture API",
        configuration=ModelConnection(
            protocol="chat_completions", base_url="https://models.invalid/v1", model="fixture-model"
        ),
        credential=SecretStr("private-provider-credential"),
        shared=True,
    )
    connection = service.save_connection(actor, request)
    return SimpleNamespace(
        service=service,
        manager=manager,
        admin=admin,
        member=member,
        actor=actor,
        member_actor=member_actor,
        clock=clock,
        connection=connection,
        request=request,
    )


def ask(models, *, actor=None, prompt="What is available?"):
    request = AskModel(connection_id=models.connection.id, client_request_id=uuid4(), prompt=prompt)
    return models.service.submit(actor or models.member_actor, request), request


def chat(text="Fixture answer", *, usage=True):
    body = {
        "id": "fixture-response",
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
    }
    if usage:
        body["usage"] = {"prompt_tokens": 100, "completion_tokens": 20}
    return body


async def execute(models, run, respond, *, tools=()):
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = ModelExecutor(models.service, FunctionalReadRuntime(tools), ModelTransport(client))
        await runner.start()
        # Startup legitimately interrupts previously enqueued requests. Submit only after start.
        try:
            return await run(runner)
        finally:
            await runner.close()


def test_zero_budget_still_accumulates_known_usage_and_tracks_missing_reports():
    assert ModelBudget(daily_limit_usd=0).unlimited
    totals = ModelUsageTotals().add(
        ModelResult(
            outcome="completed", text="answer", usage={"input_tokens": 20, "output_tokens": 5}
        ),
        cost_usd=Decimal("0.01"),
    )
    totals = totals.add(ModelResult(outcome="failed", error_code="provider_unavailable"))
    assert totals.attempts == 2 and totals.completed == 1 and totals.failed == 1
    assert totals.known_input_tokens == 20 and totals.known_output_tokens == 5
    assert totals.missing_input_reports == totals.missing_output_reports == 1
    assert totals.known_cost_usd == Decimal("0.01") and totals.full_cost_usd is None


def test_connection_configuration_is_admin_only_and_members_never_receive_secrets(models):
    m = models
    view = m.service.workspace(m.member_actor)
    assert not view.can_manage_shared and view.connections[0].configuration is None
    assert not view.connections[0].editable and view.connections[0].model == "fixture-model"
    with pytest.raises(DomainError) as denied:
        m.service.save_connection(
            m.member_actor, m.request.model_copy(update={"connection_id": uuid4()})
        )
    assert denied.value.status == 403
    assert "private-provider-credential" not in m.service.workspace(m.actor).model_dump_json()
    changed = m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={"credential": None, "expected_version": 1, "label": "Changed"}
        ),
    )
    assert changed.version == 2
    with pytest.raises(DomainError) as conflict:
        m.service.save_connection(m.actor, m.request.model_copy(update={"expected_version": 1}))
    assert conflict.value.status == 409


@pytest.mark.parametrize("protocol", ["chat_completions", "openai_responses"])
def test_external_attempt_is_committed_before_send_and_result_is_durable(models, protocol):
    m = models
    if protocol == "openai_responses":
        m.connection = m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={
                    "connection_id": uuid4(),
                    "configuration": m.request.configuration.model_copy(
                        update={"protocol": protocol}
                    ),
                }
            ),
        )
    sent = []

    def respond(request):
        with m.service.sessions() as db:
            rows = list(db.scalars(select(ModelInvocationRow)))
            assert len(rows) == 1 and rows[0].state == "started"
        sent.append(request)
        if protocol == "openai_responses":
            from tests.test_model_providers import response_body, sse

            return sse(
                response_body(
                    output=[
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Fixture answer"}],
                        }
                    ],
                    usage={"input_tokens": 100, "output_tokens": 20},
                )
            )
        return httpx.Response(200, json=chat())

    async def run(runner):
        (view, created), request = ask(m)
        assert created
        runner.launch(m.member_actor, m.member, view.id)
        await runner._tasks[view.id]
        saved = m.service.read_run(m.member_actor, view.id)
        assert saved.state == "completed" and saved.answer == "Fixture answer"
        duplicate, created = m.service.submit(m.member_actor, request)
        assert not created and duplicate == saved
        return saved

    saved = asyncio.run(execute(m, run, respond))
    assert len(sent) == 1
    with m.service.sessions() as db:
        invocation = db.scalars(select(ModelInvocationRow)).one()
        assert invocation.input_tokens == 100 and invocation.output_tokens == 20
        assert (
            invocation.cost_usd is None
            and "private-provider-credential" not in invocation.usage_report
        )
        assert db.get(ModelRunRow, str(saved.id)).state == "completed"
    m.clock[0] += timedelta(seconds=1)
    totals = m.service.usage(m.member_actor, m.clock[0] - timedelta(days=1), m.clock[0])
    assert totals.totals.attempts == 1 and totals.totals.known_input_tokens == 100
    assert totals.totals.missing_cost_reports == 1 and totals.budget.unlimited
    assert len(totals.by_model) == 1 and not totals.groups_truncated
    assert totals.by_model[0].protocol == protocol and totals.by_model[0].model == "fixture-model"
    assert totals.by_model[0].totals == totals.totals
    own_admin = m.service.usage(m.actor, m.clock[0] - timedelta(days=1), m.clock[0])
    assert own_admin.totals.attempts == 0 and not own_admin.by_model
    whole = m.service.usage(m.actor, m.clock[0] - timedelta(days=1), m.clock[0], workspace=True)
    assert whole.by_model == totals.by_model


def test_member_run_and_workspace_usage_cannot_cross_user_boundaries(models):
    m = models
    (run, _), request = ask(m)
    with pytest.raises(DomainError) as denied:
        m.service.read_run(m.actor, run.id)
    assert denied.value.status == 404
    with pytest.raises(DomainError):
        m.service.cancel(m.actor, run.id)
    with pytest.raises(DomainError) as denied:
        m.service.usage(m.member_actor, m.clock[0] - timedelta(days=1), m.clock[0], workspace=True)
    assert denied.value.status == 403
    with pytest.raises(DomainError) as conflict:
        m.service.submit(m.member_actor, request.model_copy(update={"prompt": "Changed"}))
    assert conflict.value.status == 409
    with pytest.raises(DomainError) as busy:
        ask(m)
    assert busy.value.code == "MODEL_BUSY"


def test_restart_interrupts_committed_attempt_without_reissuing_it(models):
    m = models
    (run, _), _ = ask(m)
    m.service.claim(m.member_actor, run.id)
    identifier = m.service.begin_invocation(
        m.member_actor,
        run.id,
        1,
        ModelRequest(
            instructions="Read only", messages=(ModelMessage(role="user", text="Question"),)
        ),
    )
    assert m.service.recover() == 1 and m.service.recover() == 0
    assert m.service.read_run(m.member_actor, run.id).state == "interrupted"
    with m.service.sessions() as db:
        row = db.get(ModelInvocationRow, str(identifier))
        assert row.state == "interrupted" and row.input_tokens is None
    runner = ModelExecutor(m.service, FunctionalReadRuntime(()))

    async def check_lock():
        await runner.start()
        second = ModelExecutor(m.service, FunctionalReadRuntime(()))
        try:
            with pytest.raises(CredentialUnavailable):
                await second.start()
        finally:
            await runner.close()

    asyncio.run(check_lock())


@pytest.mark.parametrize("failure", ("authentication", "invalid_response"))
def test_provider_failure_preserves_missing_usage_and_does_not_retry(models, failure):
    m = models
    calls = []

    def respond(request):
        calls.append(request)
        if failure == "authentication":
            return httpx.Response(401, text="private-provider-credential")
        body = chat()
        body["usage"]["extra"] = {"diagnostic": "OVERFLOW"}
        return httpx.Response(200, content=json.dumps(body).replace('"OVERFLOW"', "1e309"))

    async def run(runner):
        (view, _), _ = ask(m)
        runner.launch(m.member_actor, m.member, view.id)
        await runner._tasks[view.id]
        result = m.service.read_run(m.member_actor, view.id)
        assert result.state == "failed" and result.error_code == failure and result.answer == ""

    asyncio.run(execute(m, run, respond))
    assert len(calls) == 1
    with m.service.sessions() as db:
        invocation = db.scalars(select(ModelInvocationRow)).one()
        assert invocation.state == "failed" and invocation.error_code == failure
        assert invocation.usage_report == "{}"
    m.clock[0] += timedelta(seconds=1)
    totals = m.service.usage(m.actor, m.clock[0] - timedelta(days=1), m.clock[0], workspace=True)
    assert totals.totals.failed == 1 and totals.totals.missing_input_reports == 1
    assert totals.totals.full_cost_usd is None


def test_model_read_tool_loop_uses_bound_actor_and_keeps_unknown_facts(models):
    m = models
    read = []

    class Input(BaseModel):
        node_id: str

    class Output(BaseModel):
        state: str

    def hardware(actor, query):
        assert actor.subject == m.member_actor.subject and query.node_id == "node-a"
        read.append(True)
        return Output(state="unknown")

    tool = bind_read_tool("vega.hardware.general", Input, Output, hardware)
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            assert body["tools"][0]["function"]["name"] == "vega_hardware_general"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "read-1",
                                        "type": "function",
                                        "function": {
                                            "name": "vega_hardware_general",
                                            "arguments": '{"node_id":"node-a"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                },
            )
        assert json.loads(body["messages"][-1]["content"])["facts"]["state"] == "unknown"
        return httpx.Response(200, json=chat("The observed GPU state is unknown."))

    async def run(runner):
        (view, _), _ = ask(m)
        runner.launch(m.member_actor, m.member, view.id)
        await runner._tasks[view.id]
        assert (
            m.service.read_run(m.member_actor, view.id).answer
            == "The observed GPU state is unknown."
        )
        saved = m.service.read_run(m.member_actor, view.id)
        assert len(saved.evidence) == 1 and saved.evidence[0].facts == {"state": "unknown"}
        assert saved.evidence[0].tool == "vega.hardware.general"
        assert saved.evidence[0].role_id == "vega"
        with pytest.raises(RuntimeError, match="Captured model read evidence"):
            command.downgrade(Config("alembic.ini"), "0068")
        with m.service.sessions() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_REVISION

    asyncio.run(execute(m, run, respond, tools=(tool,)))
    assert len(calls) == 2 and read == [True]


def test_cancellation_stops_stream_and_records_interrupted_attempt(models):
    m = models
    entered = asyncio.Event()
    closed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            closed.append(True)

    def respond(_):
        return httpx.Response(200, stream=Stream())

    async def run(runner):
        (view, _), _ = ask(m)
        runner.launch(m.member_actor, m.member, view.id)
        task = runner._tasks[view.id]
        await entered.wait()
        await runner.cancel(m.member_actor, view.id)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert m.service.read_run(m.member_actor, view.id).state == "cancelled"

    asyncio.run(execute(m, run, respond))
    assert closed == [True]
    with m.service.sessions() as db:
        assert db.scalars(select(ModelInvocationRow)).one().state == "interrupted"


def test_simultaneous_duplicate_submission_creates_one_request(models, settings):
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL concurrent uniqueness")
    m = models
    request = AskModel(connection_id=m.connection.id, client_request_id=uuid4(), prompt="Question")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: m.service.submit(m.member_actor, request), range(2)))
    assert len({view.id for view, _ in results}) == 1
    assert sum(created for _, created in results) == 1


def test_model_configuration_and_usage_history_prevent_schema_downgrade(models):
    command.downgrade(Config("alembic.ini"), "0067")
    with pytest.raises(RuntimeError, match="Model configuration or usage history"):
        command.downgrade(Config("alembic.ini"), "0066")
    with models.service.sessions() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0067"
    command.upgrade(Config("alembic.ini"), "head")


def test_personal_chatgpt_catalog_selection_execution_and_signout_are_owner_scoped(
    models, signing_key, tmp_path
):
    m = models
    oauth = OAuthFixture(tmp_path, signing_key)
    oauth.owner, oauth.vault = m.member, m.service.vault
    oauth.service.vault = m.service.vault
    local = ChatGPTLocal(oauth.service)
    m.service.chatgpt = local
    identifier = m.service.personal_chatgpt_id(m.member)
    start, query = oauth.start(connection_id=identifier)
    oauth.finish(start, query)
    catalog = local.catalog(m.member, identifier)
    assert [item.slug for item in catalog.models] == ["fixture-model-b", "fixture-model-a"]
    with pytest.raises(DomainError):
        m.service.save_chatgpt(
            m.member_actor, SavePersonalChatGPT(expected_version=0, model="not-in-catalog")
        )
    selected = m.service.save_chatgpt(
        m.member_actor, SavePersonalChatGPT(expected_version=0, model="fixture-model-b")
    )
    assert selected.owned and selected.enabled and not selected.shared
    assert m.service.workspace(m.member_actor).chatgpt.connected
    with pytest.raises(DomainError):
        m.service.submit(
            m.actor,
            AskModel(connection_id=selected.id, client_request_id=uuid4(), prompt="Other account"),
        )
    with pytest.raises(DomainError):
        m.service.save_chatgpt(
            m.actor, SavePersonalChatGPT(expected_version=0, model="fixture-model-b")
        )
    m.connection = selected
    calls = []

    def respond(request):
        assert request.headers["authorization"] == "Bearer access-one"
        assert request.url.path == "/v1/responses"
        from tests.test_model_providers import response_body, sse

        calls.append(json.loads(request.content))

        return sse(response_body(usage={"input_tokens": 21, "output_tokens": 4}))

    async def run(runner):
        (view, created), _ = ask(m)
        assert created
        runner.launch(m.member_actor, m.member, view.id)
        await runner._tasks[view.id]
        continued, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=selected.id,
                client_request_id=uuid4(),
                prompt="Continue this conversation",
                conversation_id=view.conversation_id,
                expected_version=1,
            ),
        )
        runner.launch(m.member_actor, m.member, continued.id)
        await runner._tasks[continued.id]
        return m.service.read_run(m.member_actor, continued.id)

    try:
        saved = asyncio.run(execute(m, run, respond))
        assert saved.state == "completed" and saved.answer == "Available"
        with m.service.sessions() as db:
            invocations = list(db.scalars(select(ModelInvocationRow)))
            assert len(invocations) == 2
            assert all(
                value.protocol == "chatgpt_responses" and value.input_tokens == 21
                for value in invocations
            )
        assert saved.context_turns == 1 and len(calls) == 2
        assert "Continue this conversation" in json.dumps(calls[1]) and "Available" in json.dumps(
            calls[1]
        )
        result = m.service.disconnect_chatgpt(m.member_actor)
        assert result.connected is False and result.remote_revocation_confirmed is True
        assert not next(
            item
            for item in m.service.workspace(m.member_actor).connections
            if item.id == selected.id
        ).enabled
        with pytest.raises(DomainError):
            ask(m)
        assert len(oauth.token_calls()) == 1
    finally:
        local.close()
        oauth.client.close()


def test_grouped_usage_keeps_full_totals_when_model_detail_is_bounded(models):
    m = models
    with m.service.sessions.begin() as db:
        for index in range(129):
            run_id = str(uuid4())
            db.add(
                ModelRunRow(
                    id=run_id,
                    owner_id=str(m.member),
                    identity_provider=m.service.namespace.provider,
                    identity_namespace=m.service.namespace.namespace,
                    host_id=m.service.vault.host_id,
                    client_request_id=str(uuid4()),
                    connection_id=str(m.connection.id),
                    connection_version=1,
                    input_fingerprint="a" * 64,
                    prompt="Synthetic aggregate fixture",
                    answer="Fixture",
                    state="completed",
                    created_at=m.clock[0],
                    finished_at=m.clock[0] + timedelta(seconds=1),
                )
            )
            db.flush()
            db.add(
                ModelInvocationRow(
                    id=str(uuid4()),
                    run_id=run_id,
                    ordinal=1,
                    owner_id=str(m.member),
                    connection_id=str(m.connection.id),
                    connection_version=1,
                    protocol="chat_completions",
                    model=f"fixture-{index:03}",
                    role_id="aris_orchestrator",
                    request_fingerprint="b" * 64,
                    state="completed",
                    started_at=m.clock[0],
                    finished_at=m.clock[0] + timedelta(seconds=1),
                    input_tokens=10 if index < 128 else None,
                    output_tokens=2,
                    cost_usd=None,
                    usage_report="{}",
                )
            )
    m.clock[0] += timedelta(seconds=2)
    view = m.service.usage(m.member_actor, m.clock[0] - timedelta(days=1), m.clock[0])
    assert view.groups_truncated and len(view.by_model) == 128
    assert view.totals.attempts == 129 and view.totals.known_input_tokens == 1280
    assert view.totals.known_output_tokens == 258 and view.totals.missing_input_reports == 1
    assert view.totals.missing_cost_reports == 129 and view.totals.full_cost_usd is None
    assert sum(group.totals.attempts for group in view.by_model) == 128
    assert not m.service.usage(m.actor, m.clock[0] - timedelta(days=1), m.clock[0]).by_model
    # Both directions must retain nonempty legacy questions and their invocation FK rows.
    command.downgrade(Config("alembic.ini"), "0067")
    with m.service.sessions() as db:
        assert db.scalar(text("SELECT count(*) FROM model_runs")) == 129
        assert db.scalar(text("SELECT count(*) FROM model_invocations")) == 129
    command.upgrade(Config("alembic.ini"), "head")
    restored = m.service.usage(m.member_actor, m.clock[0] - timedelta(days=1), m.clock[0])
    assert restored == view
