"""Three explicit roles retain one budget, completed prefixes and strict saved steps."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.intelligence.dialogue_lifecycle import DialogueLimits
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.role_dialogue import (
    RoleDialogueProgress,
    RoleDialogueSettings,
    RoleExplanation,
)
from aris.interfaces.members.model_rendering import render_model_run
from tests.test_focused_model_roles import tool_response, tools
from tests.test_model_workspace import chat, execute, members, models

__all__ = ["members", "models"]
ROLES = ("vega", "lyra", "nova")


def request(m, **changes):
    return AskModel(
        connection_id=m.connection.id,
        client_request_id=uuid4(),
        prompt="Explain my hardware, recorded use and reservation constraints",
        role_dialogue=RoleDialogueSettings(roles=ROLES),
        **changes,
    )


def completed_prefix(m):
    accepted = request(m)
    run, _ = m.service.submit(m.member_actor, accepted)
    m.service.claim(m.member_actor, run.id)
    body = ModelRequest(
        instructions="Explain only your own authorized facts",
        messages=(ModelMessage(role="user", text="Question"),),
    )
    for ordinal, role in enumerate(ROLES[:2], 1):
        attempt = m.service.begin_invocation(m.member_actor, run.id, ordinal, body)
        m.service.finish_invocation(
            attempt, ModelResult(outcome="completed", text=role + " answer")
        )
        m.service.complete_role_explanation(
            m.member_actor, run.id, attempt, role + " answer", expected_owner=m.member
        )
    third = m.service.begin_invocation(m.member_actor, run.id, 3, body)
    return accepted, run, third


@pytest.mark.parametrize("ending", ["cancel", "restart"])
def test_third_role_stop_keeps_both_completed_steps_without_replay(models, ending):
    m = models
    accepted, run, third = completed_prefix(m)
    if ending == "cancel":
        m.service.cancel(m.member_actor, run.id)
        # A confirmed late provider result can still be counted, but never
        # appended to the cancelled run or converted into success.
        m.service.finish_invocation(third, ModelResult(outcome="completed", text="Late Nova"))
        with pytest.raises(DomainError):
            m.service.complete_role_explanation(
                m.member_actor, run.id, third, "Late Nova", expected_owner=m.member
            )
    else:
        assert m.service.recover() == 1
    saved = m.service.read_run(m.member_actor, run.id)
    assert saved.state == ("cancelled" if ending == "cancel" else "interrupted")
    assert saved.answer == "" and saved.role_dialogue.active_role == "nova"
    assert tuple(step.role for step in saved.role_dialogue.responses) == ROLES[:2]
    rendered = render_model_run(saved)
    assert len(rendered.role_explanations) == 2 and len(rendered.role_usage) == 3
    assert "Vega" not in rendered.answer_html
    assert rendered.role_explanations[1].answer == "lyra answer"
    duplicate, fresh = m.service.submit(m.member_actor, accepted)
    assert not fresh and duplicate.id == run.id and duplicate.state == saved.state
    assert m.service.conversation_usage(m.member_actor, run.conversation_id).totals.attempts == 3
    assert [group.totals.attempts for group in saved.role_usage] == [1, 1, 1]
    assert not saved.role_usage[-1].in_progress
    if ending == "restart":
        assert saved.role_usage[-1].totals.interrupted == 1
        assert saved.error_code == "process_restarted"


def test_shared_token_threshold_stops_before_the_third_role(models):
    m, calls = models, []

    def respond(http_request):
        calls.append(http_request)
        return httpx.Response(200, json=chat(ROLES[len(calls) - 1] + " answer"))

    async def run(runner):
        first, _ = m.service.submit(
            m.member_actor, request(m, dialogue_limits=DialogueLimits(max_turns=1, max_tokens=200))
        )
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "interrupted" and saved.error_code == "MODEL_DIALOGUE_TOKEN_LIMIT"
        assert tuple(step.role for step in saved.role_dialogue.responses) == ROLES[:2]
        assert saved.role_dialogue.active_role == "nova"
        assert [group.totals.attempts for group in saved.role_usage] == [1, 1, 0]
        assert (
            m.service.conversation_usage(m.member_actor, first.conversation_id).totals.attempts == 2
        )

    asyncio.run(execute(m, run, respond, tools=tools(m, [])))
    assert len(calls) == 2


def test_three_role_limits_reject_forged_steps_and_a_third_call_for_one_role(models):
    m = models
    settings = RoleDialogueSettings(roles=ROLES)
    assert settings.max_invocations == 6 and settings.max_role_invocations == 2
    assert "max_role_invocations" not in settings.model_dump_json()
    with pytest.raises(ValidationError):
        RoleDialogueSettings(roles=ROLES, max_invocations=2)
    with pytest.raises(ValidationError):
        RoleDialogueProgress(
            settings=settings,
            responses=(
                RoleExplanation(
                    role="vega",
                    answer="Too many attempts",
                    first_ordinal=1,
                    last_ordinal=3,
                    completed_at=m.clock[0],
                ),
            ),
        )
    with pytest.raises(ValidationError):
        RoleDialogueProgress(
            settings=RoleDialogueSettings(),
            responses=tuple(
                RoleExplanation(
                    role=role,
                    answer="Answer",
                    first_ordinal=i,
                    last_ordinal=i,
                    completed_at=m.clock[0],
                )
                for i, role in enumerate(ROLES, 1)
            ),
        )
    run, _ = m.service.submit(m.member_actor, request(m))
    m.service.claim(m.member_actor, run.id)
    body = ModelRequest(
        instructions="Only current role", messages=(ModelMessage(role="user", text="Question"),)
    )
    for ordinal in (1, 2):
        attempt = m.service.begin_invocation(m.member_actor, run.id, ordinal, body)
        m.service.finish_invocation(attempt, ModelResult(outcome="completed", text="Not yet saved"))
    with pytest.raises(DomainError) as exceeded:
        m.service.begin_invocation(m.member_actor, run.id, 3, body)
    assert exceeded.value.code == "MODEL_STEP_LIMIT"
    assert m.service.conversation_usage(m.member_actor, run.conversation_id).totals.attempts == 2


def test_third_role_keeps_the_original_eight_read_budget(models):
    m, calls, reads = models, [], []
    names = ("vega.hardware.general", "lyra.usage.mine", "nova.reservations.mine")

    def respond(http_request):
        calls.append(http_request)
        step = (len(calls) - 1) // 2
        if len(calls) % 2 == 0:
            return httpx.Response(200, json=chat(ROLES[step] + " answer"))
        body = tool_response(names[step].replace(".", "_")).json()
        source = body["choices"][0]["message"]["tool_calls"][0]
        body["choices"][0]["message"]["tool_calls"] = [
            {**source, "id": f"trio-{step}-{index}"} for index in range(3)
        ]
        return httpx.Response(200, json=body)

    async def run(runner):
        first, _ = m.service.submit(m.member_actor, request(m))
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "interrupted" and saved.error_code == "TOOL_BUDGET_EXHAUSTED"
        assert tuple(step.role for step in saved.role_dialogue.responses) == ROLES[:2]
        assert len(saved.evidence) == 8 and saved.role_dialogue.active_role == "nova"
        assert [group.totals.attempts for group in saved.role_usage] == [2, 2, 1]

    asyncio.run(execute(m, run, respond, tools=tools(m, reads)))
    assert len(calls) == 5 and [reads.count(name) for name in names] == [3, 3, 2]
