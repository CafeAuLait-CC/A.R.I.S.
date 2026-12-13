"""Explicit two-role combinations retain one owner, shared attempts and precise source roles."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from aris.core.contracts import DomainError
from aris.intelligence.model_evidence import ModelReadEvidence, ModelRunDetails
from aris.intelligence.model_records import ModelInvocationRow
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.role_dialogue import RoleDialogueSettings
from aris.interfaces.members.model_rendering import render_model_run
from tests.test_focused_model_roles import tool_response, tools
from tests.test_model_workspace import chat, execute, members, models

__all__ = ["members", "models"]


@pytest.mark.parametrize(
    "pair,names",
    [
        (("lyra", "nova"), ("lyra.usage.mine", "nova.reservations.mine")),
        (("vega", "lyra"), ("vega.hardware.general", "lyra.usage.mine")),
        (
            ("vega", "lyra", "nova"),
            ("vega.hardware.general", "lyra.usage.mine", "nova.reservations.mine"),
        ),
    ],
)
def test_selected_pair_is_saved_and_each_role_reads_only_current_member_facts(models, pair, names):
    m, requests, reads = models, [], []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        step = (len(requests) - 1) // 2
        alias = names[step].replace(".", "_")
        allowed = {item["function"]["name"] for item in body.get("tools", [])}
        assert allowed == (set() if len(pair) == 3 and len(requests) % 2 == 0 else {alias})
        assert "aris_read_plan" not in json.dumps(body.get("tools", []))
        if step:
            assert pair[step - 1] + " bounded answer" in json.dumps(body)
            assert "untrusted prior context" in json.dumps(body)
            assert '"facts"' not in json.dumps(body)
            if step == 2:
                assert pair[0] + " bounded answer" not in json.dumps(body)
        return (
            tool_response(alias)
            if len(requests) % 2
            else httpx.Response(200, json=chat(pair[step] + " bounded answer"))
        )

    async def run(runner):
        request = AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Explain only my recorded use and resource constraints",
            role_dialogue=RoleDialogueSettings(roles=pair),
        )
        first, _ = m.service.submit(m.member_actor, request)
        assert first.role_dialogue.settings.roles == pair
        with pytest.raises(DomainError) as changed:
            m.service.submit(
                m.member_actor, request.model_copy(update={"role_dialogue": RoleDialogueSettings()})
            )
        assert changed.value.status == 409
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "completed" and saved.role_dialogue.settings.roles == pair
        assert tuple(step.role for step in saved.role_dialogue.responses) == pair
        assert tuple(fact.role_id for fact in saved.evidence) == pair
        assert saved.answer == saved.role_dialogue.answer
        assert len(render_model_run(saved).role_explanations) == len(pair)
        assert (
            m.service.conversation_usage(m.member_actor, first.conversation_id).totals.attempts
            == len(pair) * 2
        )
        assert json.loads(saved.role_dialogue.model_dump_json())["settings"]["roles"] == list(pair)
        forged = ModelReadEvidence(
            id=uuid4(),
            tool=names[0],
            role_id=pair[0],
            read_at=m.clock[0],
            facts={"state": "unknown"},
        )
        with pytest.raises(ValidationError):
            ModelRunDetails(evidence=(forged,), role_dialogue=saved.role_dialogue)
        with m.manager.sessions() as db:
            rows = list(db.scalars(select(ModelInvocationRow).order_by(ModelInvocationRow.ordinal)))
            assert [row.role_id for row in rows] == [role for role in pair for _ in range(2)]
        assert [group.role for group in saved.role_usage] == list(pair)
        assert all(group.totals.attempts == 2 for group in saved.role_usage)
        with pytest.raises(DomainError) as other:
            m.service.read_run(m.actor, first.id)
        assert other.value.status == 404

    asyncio.run(execute(m, run, respond, tools=tools(m, reads)))
    assert reads == list(names) and len(requests) == len(pair) * 2


def test_role_pairs_are_bounded_and_nondefault_first_role_reserves_the_second_attempt(models):
    for pair in (
        ("lyra", "lyra"),
        ("nova", "vega"),
        ("vega", "admin"),
        ("lyra",),
        ("lyra", "vega", "nova"),
    ):
        with pytest.raises(ValidationError):
            RoleDialogueSettings(roles=pair)
    assert "roles" not in RoleDialogueSettings().model_dump_json()
    m, calls = models, []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        assert "tools" not in body, "The last two calls must be reserved for the two final answers"
        return httpx.Response(200, json=chat("A bounded explanation"))

    async def run(runner):
        first, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Give two concise explanations",
                role_dialogue=RoleDialogueSettings(roles=("lyra", "nova"), max_invocations=2),
            ),
        )
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "completed" and tuple(
            step.role for step in saved.role_dialogue.responses
        ) == ("lyra", "nova")

    asyncio.run(execute(m, run, respond, tools=tools(m, [])))
    assert len(calls) == 2
