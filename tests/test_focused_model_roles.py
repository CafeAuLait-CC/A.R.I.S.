import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.intelligence.functional import bind_read_tool
from aris.intelligence.model_evidence import ModelReadEvidence, ModelRunDetails
from aris.intelligence.model_records import ModelInvocationRow
from aris.intelligence.model_workspace_schemas import AskModel
from aris.interfaces.slack.direct_contracts import DirectControl
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import chat, execute
from tests.test_model_workspace import models as models

ROLES = (
    ("vega", "vega.hardware.general", "lyra.usage.mine"),
    ("lyra", "lyra.usage.mine", "nova.reservations.mine"),
    ("nova", "nova.reservations.mine", "vega.hardware.general"),
)


class Input(AccessContract):
    node_id: str


class Output(AccessContract):
    state: str


def tools(m, reads):
    def handler(name):
        def read(actor, query):
            assert actor.subject == m.member_actor.subject and query.node_id == "node-a"
            reads.append(name)
            return Output(state="unknown")

        return read

    return tuple(bind_read_tool(name, Input, Output, handler(name)) for _, name, _ in ROLES)


def tool_response(alias):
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
                                "id": "focused-read",
                                "type": "function",
                                "function": {"name": alias, "arguments": '{"node_id":"node-a"}'},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        },
    )


@pytest.mark.parametrize("purpose,name,other", ROLES)
def test_focused_conversation_only_exposes_its_role_preserves_unknown_and_pins_branch(
    models, purpose, name, other
):
    m = models
    reads, calls = [], []
    alias = name.replace(".", "_")

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        assert {item["function"]["name"] for item in body["tools"]} == {alias}
        if len(calls) == 1:
            return tool_response(alias)
        assert json.loads(body["messages"][-1]["content"])["facts"] == {"state": "unknown"}
        return httpx.Response(200, json=chat("The observed state is unknown."))

    async def run(runner):
        request = AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Query this role",
            purpose=purpose,
        )
        view, _ = m.service.submit(m.member_actor, request)
        runner.launch(m.member_actor, m.member, view.id)
        await runner._tasks[view.id]
        saved = m.service.read_run(m.member_actor, view.id)
        assert saved.state == "completed" and saved.purpose == purpose
        assert len(saved.evidence) == 1 and saved.evidence[0].role_id == purpose
        assert saved.evidence[0].facts == {"state": "unknown"}
        with m.manager.sessions() as db:
            assert set(db.scalars(select(ModelInvocationRow.role_id))) == {purpose}
        for change in (
            {"conversation_id": view.conversation_id, "expected_version": 1},
            {"parent_conversation_id": view.conversation_id, "parent_turn": 1},
        ):
            with pytest.raises(DomainError):
                m.service.submit(
                    m.member_actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="Change the fixed role",
                        purpose="chat",
                        **change,
                    ),
                )
        branch, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Branch",
                parent_conversation_id=view.conversation_id,
                parent_turn=1,
            ),
        )
        assert (
            branch.purpose == purpose
            and m.service.claim(m.member_actor, branch.id).run.purpose == purpose
        )

    asyncio.run(execute(m, run, respond, tools=tools(m, reads)))
    assert reads == [name] and len(calls) == 2


@pytest.mark.parametrize("purpose,name,other", ROLES)
def test_other_role_tool_names_and_forged_evidence_cannot_expand_a_focused_conversation(
    models, purpose, name, other
):
    m = models
    reads, calls = [], []

    def respond(request):
        calls.append(json.loads(request.content))
        return tool_response(other.replace(".", "_"))

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Try an unadvertised tool",
                purpose=purpose,
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner._tasks[view.id]
        saved = m.service.read_run(m.member_actor, view.id)
        assert (
            saved.state == "failed"
            and saved.error_code == "invalid_response"
            and not saved.evidence
        )
        next_run, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Check evidence guard",
                purpose=purpose,
            ),
        )
        m.service.claim(m.member_actor, next_run.id)
        foreign = ModelReadEvidence(
            id=uuid4(),
            tool=other,
            role_id=next(role for role, tool, _ in ROLES if tool == other),
            read_at=m.clock[0],
            facts={"state": "unknown"},
        )
        with pytest.raises(ValidationError):
            ModelRunDetails(purpose=purpose, evidence=(foreign,))
        with pytest.raises(DomainError) as denied:
            m.service.record_evidence(m.member_actor, next_run.id, foreign, expected_owner=m.member)
        assert denied.value.code == "TOOL_NOT_ALLOWED"
        assert not m.service.read_run(m.member_actor, next_run.id).evidence
        with pytest.raises(ValidationError):
            DirectControl(binding_id=uuid4(), version=1, action="purpose", purpose=purpose)

    asyncio.run(execute(m, run, respond, tools=tools(m, reads)))
    assert reads == [] and len(calls) == 1
