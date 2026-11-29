"""An explicit, persisted purpose removes tools server-side and cannot change mid-conversation."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_evidence import ModelReadEvidence, ModelRunDetails
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_schemas import ModelConnection, ModelMessage, ModelRequest
from aris.intelligence.model_wire import encode_request
from aris.intelligence.model_workspace_schemas import AskModel
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members
from tests.test_model_conversations import complete, request
from tests.test_model_workspace import chat, execute
from tests.test_model_workspace import models as models
from tests.test_model_workspace_api import login, save
from tests.test_model_workspace_api import model_app as model_app


class ObservedRuntime(FunctionalReadRuntime):
    def __init__(self):
        super().__init__(())
        self.opened = []

    def open_session(self, role_id, actor, *, max_calls=4):
        self.opened.append(role_id)
        return super().open_session(role_id, actor, max_calls=max_calls)


@pytest.mark.parametrize("protocol", ["chat_completions", "openai_responses", "anthropic_messages"])
def test_general_conversation_sends_no_tools_and_keeps_its_purpose_when_continued(models, protocol):
    m = models
    if protocol != "chat_completions":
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
    bodies = []

    def respond(query):
        body = json.loads(query.content)
        bodies.append(body)
        assert "tools" not in body
        assert "general conversation mode" in json.dumps(body)
        if protocol == "openai_responses":
            from tests.test_model_providers import response_body, sse

            return sse(response_body())
        if protocol == "anthropic_messages":
            return httpx.Response(
                200,
                json={
                    "id": "fixture",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hello"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 3},
                },
            )
        return httpx.Response(200, json=chat("Hello"))

    opened = ObservedRuntime()

    async def run(runner):
        runner.tools = opened
        first, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Remember a general conversation marker.",
                purpose="chat",
            ),
        )
        runner.launch(m.member_actor, m.member, first.id)
        await runner._tasks[first.id]
        second, _ = m.service.submit(m.member_actor, request(m, "Repeat the marker", first))
        runner.launch(m.member_actor, m.member, second.id)
        await runner._tasks[second.id]
        return m.service.read_run(m.member_actor, second.id)

    saved = asyncio.run(execute(m, run, respond))
    assert saved.state == "completed" and saved.purpose == "chat" and saved.context_turns == 1
    assert not saved.evidence and not opened.opened and len(bodies) == 2
    assert "Remember a general conversation marker." in json.dumps(bodies[1])
    view = m.service.read_conversation(m.member_actor, saved.conversation_id)
    assert view.purpose == "chat" and all(item.purpose == "chat" for item in view.runs)


def test_purpose_is_fixed_and_general_runs_refuse_resource_evidence(models):
    m = models
    first, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Hello",
            purpose="chat",
        ),
    )
    m.service.claim(m.member_actor, first.id)
    evidence = ModelReadEvidence(
        id=uuid4(),
        tool="vega.hardware.general",
        role_id="vega",
        read_at=m.clock[0],
        facts={"status": "unknown"},
    )
    with pytest.raises(DomainError) as denied:
        m.service.record_evidence(m.member_actor, first.id, evidence, expected_owner=m.member)
    assert denied.value.code == "TOOL_NOT_ALLOWED"
    with pytest.raises(ValidationError):
        ModelRunDetails(purpose="chat", evidence=(evidence,))
    m.service.finish_run(m.member_actor, first.id, expected_owner=m.member, answer="Hello")
    with pytest.raises(DomainError) as changed:
        m.service.submit(
            m.member_actor,
            request(m, "Change purpose", first).model_copy(
                update={"purpose": "resources"},
            ),
        )
    assert changed.value.code == "MODEL_CONVERSATION_CHANGED"
    assert (
        m.service.read_conversation(m.member_actor, first.conversation_id).conversation.version == 1
    )
    resource, execution = complete(m)
    assert resource.purpose == "resources" and not execution.history
    with m.service.sessions() as db:
        assert db.get(ModelRunRow, str(resource.id)).result_details == "{}"


def test_unsolicited_function_output_does_not_open_a_tool_session_in_general_mode(models):
    m = models
    observed = ObservedRuntime()

    def respond(query):
        assert "tools" not in json.loads(query.content)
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
                                    "id": "forged-read",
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

    async def run(runner):
        runner.tools = observed
        value, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Show a private resource anyway",
                purpose="chat",
            ),
        )
        runner.launch(m.member_actor, m.member, value.id)
        await runner._tasks[value.id]
        return m.service.read_run(m.member_actor, value.id)

    value = asyncio.run(execute(m, run, respond))
    assert value.state == "failed" and value.error_code == "invalid_response"
    assert not value.evidence and not observed.opened


def test_general_purpose_is_visible_after_http_refresh_and_cannot_accept_a_tool_list(model_app):
    client, executor, _ = model_app
    headers = login(client)
    connection = save(client, headers).json()["id"]
    body = {
        "action": "ask",
        "request": {
            "connection_id": connection,
            "client_request_id": str(uuid4()),
            "prompt": "Hello",
            "purpose": "chat",
        },
    }
    response = client.post("/internal/members/general", headers=headers, json=body)
    assert response.status_code == 200 and response.json()["purpose"] == "chat"

    async def wait():
        await asyncio.gather(*tuple(executor._tasks.values()))

    client.portal.call(wait)
    value = client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "conversation",
            "conversation_id": response.json()["conversation_id"],
        },
    )
    assert value.status_code == 200 and value.json()["purpose"] == "chat"
    assert value.json()["runs"][0]["purpose"] == "chat"
    forbidden = {**body, "request": {**body["request"], "tools": ["vega.hardware.general"]}}
    assert (
        client.post("/internal/members/general", headers=headers, json=forbidden).status_code == 422
    )


def test_chatgpt_general_request_also_omits_tool_namespace():
    body = encode_request(
        ModelConnection(
            protocol="chatgpt_responses", base_url="https://api.openai.com/v1", model="fixture"
        ),
        ModelRequest(
            instructions="General conversation", messages=(ModelMessage(role="user", text="Hello"),)
        ),
    )
    assert "tools" not in body and not body["store"] and body["stream"]


@pytest.mark.parametrize("protocol", ["chat_completions", "openai_responses", "anthropic_messages"])
def test_resource_answers_receive_current_server_time_and_current_user_timezone(models, protocol):
    from sqlalchemy import update

    from aris.core.access.models import User
    from tests.test_model_conversations import request

    m = models
    if protocol != "chat_completions":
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
    with m.manager.sessions.begin() as db:
        db.execute(update(User).where(User.id == str(m.member)).values(timezone="Asia/Shanghai"))
    bodies = []

    def respond(query):
        body = json.loads(query.content)
        bodies.append(body)
        text = json.dumps(body)
        assert "Current user timezone: " + ("Asia/Shanghai" if len(bodies) == 1 else "UTC") in text
        assert m.clock[0].isoformat() in text
        if len(bodies) == 1:
            assert m.clock[0].astimezone(ZoneInfo("Asia/Shanghai")).isoformat() in text
        if protocol == "openai_responses":
            from tests.test_model_providers import response_body, sse

            return sse(response_body())
        if protocol == "anthropic_messages":
            return httpx.Response(
                200,
                json={
                    "id": "fixture",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hello"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 3},
                },
            )
        return httpx.Response(200, json=chat("Hello"))

    async def run(runner):
        first, _ = m.service.submit(m.member_actor, request(m, "What time is tomorrow?"))
        runner.launch(m.member_actor, m.member, first.id)
        await runner._tasks[first.id]
        with m.manager.sessions.begin() as db:
            db.execute(update(User).where(User.id == str(m.member)).values(timezone="UTC"))
        m.clock[0] += timedelta(days=1)
        second, _ = m.service.submit(m.member_actor, request(m, "What time is it now?", first))
        runner.launch(m.member_actor, m.member, second.id)
        await runner._tasks[second.id]
        return m.service.read_run(m.member_actor, second.id)

    saved = asyncio.run(execute(m, run, respond))
    assert saved.state == "completed" and len(bodies) == 2 and saved.context_turns == 1
