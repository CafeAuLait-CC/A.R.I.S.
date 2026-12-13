"""Finite role explanations keep their two-step authority and one attempt/usage budget."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from aris.core.contracts import DomainError
from aris.intelligence.dialogue_lifecycle import DialogueLimits
from aris.intelligence.model_evidence import ModelReadEvidence, ModelRunDetails
from aris.intelligence.model_records import ModelInvocationRow
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult, ModelTool
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.role_dialogue import (
    RoleDialogueProgress,
    RoleDialogueSettings,
    RoleExplanation,
    explanation_messages,
)
from tests.test_focused_model_roles import tool_response, tools
from tests.test_member_portal_core import members as members
from tests.test_model_pricing import price, save
from tests.test_model_workspace import chat, execute
from tests.test_model_workspace import models as models


def ask(m, **changes):
    return AskModel(
        connection_id=m.connection.id,
        client_request_id=uuid4(),
        prompt="Explain my GPU status and reservation constraints",
        role_dialogue=RoleDialogueSettings(),
        **changes,
    )


def test_explanation_contract_preserves_old_defaults_and_only_admits_independent_sessions():
    connection = uuid4()
    plain = AskModel(connection_id=connection, client_request_id=uuid4(), prompt="Question")
    assert "role_dialogue" not in plain.model_dump_json()
    assert ModelRunDetails().model_dump_json(exclude_defaults=True) == "{}"
    for changes in (
        {"purpose": "chat"},
        {"conversation_id": uuid4(), "expected_version": 1},
        {"parent_conversation_id": uuid4(), "parent_turn": 1},
        {"dialogue_limits": {"max_turns": 2}},
        {"role_dialogue": {"roles": ["vega", "nova", "lyra"]}},
        {"role_dialogue": {"max_invocations": 7}},
    ):
        data = {**plain.model_dump(), "role_dialogue": {}, **changes}
        with pytest.raises(ValidationError):
            AskModel.model_validate(data)
    progress = RoleDialogueProgress(settings=RoleDialogueSettings())
    saved = json.loads(
        ModelRunDetails(role_dialogue=progress).model_dump_json(exclude_defaults=True)
    )
    assert saved["role_dialogue"]["settings"] == {
        "kind": "resource_explanation",
        "max_invocations": 6,
        "timeout_seconds": 180,
    }
    assert progress.active_role == "vega" and progress.first_ordinal == 1
    assert [message.text for message in explanation_messages("Only this question", progress)] == [
        "Only this question"
    ]


def test_two_roles_share_one_run_recheck_facts_and_preserve_exact_owner_usage(models):
    m = models
    save(m, pricing=price())
    bodies, reads = [], []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        allowed = {value["function"]["name"] for value in body.get("tools", [])}
        if len(bodies) <= 2:
            assert allowed == {"vega_hardware_general"}
            return (
                tool_response("vega_hardware_general")
                if len(bodies) == 1
                else httpx.Response(200, json=chat("Vega observed unknown hardware."))
            )
        assert allowed == {"nova_reservations_mine"}
        if len(bodies) == 3:
            context = json.dumps(body)
            assert (
                "Vega observed unknown hardware." in context
                and "untrusted prior context" in context
            )
            assert "focused-read" not in context and '"facts"' not in context
            return tool_response("nova_reservations_mine")
        return httpx.Response(200, json=chat("Nova reports unknown reservation facts."))

    async def run(runner):
        request = ask(m)
        first, fresh = m.service.submit(m.member_actor, request)
        assert fresh and first.role_dialogue.active_role == "vega"
        assert [group.role for group in first.role_usage] == ["vega", "nova"]
        assert all(
            group.totals.attempts == 0 and group.first_ordinal is None for group in first.role_usage
        )
        duplicate, fresh = m.service.submit(m.member_actor, request)
        assert not fresh and duplicate.id == first.id
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "completed" and saved.role_dialogue.active_role is None
        assert [step.role for step in saved.role_dialogue.responses] == ["vega", "nova"]
        assert [
            (step.first_ordinal, step.last_ordinal) for step in saved.role_dialogue.responses
        ] == [(1, 2), (3, 4)]
        assert saved.answer == saved.role_dialogue.answer
        assert [fact.role_id for fact in saved.evidence] == ["vega", "nova"]
        usage = m.service.conversation_usage(m.member_actor, first.conversation_id)
        assert usage.accepted_questions == 1 and usage.totals.attempts == 4
        assert usage.totals.known_input_tokens == 220 and usage.totals.known_output_tokens == 46
        assert [group.totals.attempts for group in saved.role_usage] == [2, 2]
        assert all(
            group.totals.known_input_tokens == 110 and group.totals.known_output_tokens == 23
            for group in saved.role_usage
        )
        assert all(
            group.in_progress == 0
            and group.totals.missing_cost_reports == 0
            and group.totals.cost_basis == "configured_estimate"
            and group.totals.full_cost_usd == Decimal("0.00045")
            for group in saved.role_usage
        )
        assert (
            sum(group.totals.known_cost_usd for group in saved.role_usage)
            == usage.totals.known_cost_usd
            == Decimal("0.0009")
        )
        assert (
            m.service.read_conversation(m.member_actor, first.conversation_id).runs[0].role_usage
            == saved.role_usage
        )
        with m.manager.sessions() as db:
            rows = list(db.scalars(select(ModelInvocationRow).order_by(ModelInvocationRow.ordinal)))
            assert [row.role_id for row in rows] == ["vega", "vega", "nova", "nova"]
        for parameters in (
            {"conversation_id": first.conversation_id, "expected_version": 1},
            {"parent_conversation_id": first.conversation_id, "parent_turn": 1},
        ):
            with pytest.raises(DomainError):
                m.service.submit(
                    m.member_actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="More",
                        **parameters,
                    ),
                )
        with pytest.raises(DomainError) as other:
            m.service.read_run(m.actor, first.id)
        assert other.value.status == 404

    asyncio.run(execute(m, run, respond, tools=tools(m, reads)))
    assert reads == ["vega.hardware.general", "nova.reservations.mine"] and len(bodies) == 4


@pytest.mark.parametrize("reported", [True, False])
def test_shared_token_limit_or_missing_report_stops_before_second_role(models, reported):
    m = models
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=chat("First role completed", usage=reported))

    async def run(runner):
        first, _ = m.service.submit(
            m.member_actor, ask(m, dialogue_limits=DialogueLimits(max_turns=1, max_tokens=100))
        )
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "interrupted" and saved.error_code == (
            "MODEL_DIALOGUE_TOKEN_LIMIT" if reported else "MODEL_DIALOGUE_USAGE_UNVERIFIED"
        )
        assert len(saved.role_dialogue.responses) == 1 and saved.role_dialogue.active_role == "nova"
        assert saved.role_dialogue.responses[0].answer == "First role completed"
        assert (
            m.service.conversation_usage(m.member_actor, first.conversation_id).totals.attempts == 1
        )
        recorded, not_started = saved.role_usage
        assert recorded.totals.attempts == 1 and not_started.totals.attempts == 0
        assert recorded.totals.missing_input_reports == int(not reported)
        assert recorded.totals.full_cost_usd is None and not_started.first_ordinal is None
        with pytest.raises(DomainError) as recovery:
            m.service.submit(
                m.member_actor,
                AskModel(
                    connection_id=m.connection.id,
                    client_request_id=uuid4(),
                    prompt="Restart this explanation as a model branch",
                    recover_run_id=saved.id,
                    confirm_model_change=True,
                    expected_connection_version=1,
                ),
            )
        assert recovery.value.code == "MODEL_CONVERSATION_CHANGED"

    asyncio.run(execute(m, run, respond))
    assert len(calls) == 1


def test_cancel_preserves_first_role_and_interrupts_second_without_replay(models):
    m = models
    entered = asyncio.Event()
    calls = []
    ask_request = ask(m)

    async def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json=chat("Retained Vega explanation"))
        entered.set()
        await asyncio.Event().wait()

    async def run(runner):
        first, _ = m.service.submit(m.member_actor, ask_request)
        runner.launch(m.member_actor, m.member, first.id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        active = m.service.read_run(m.member_actor, first.id)
        assert active.role_usage[0].totals.attempts == active.role_usage[1].in_progress == 1
        assert active.role_usage[1].totals.missing_input_reports == 1
        await runner.cancel(m.member_actor, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "cancelled" and len(saved.role_dialogue.responses) == 1
        assert saved.role_dialogue.responses[0].answer == "Retained Vega explanation"
        assert saved.role_usage[1].totals.interrupted == 1 and saved.role_usage[1].in_progress == 0
        assert m.service.recover() == 0
        duplicate, fresh = m.service.submit(m.member_actor, ask_request)
        assert not fresh and duplicate.id == saved.id
        return saved

    saved = asyncio.run(execute(m, run, respond))
    assert len(calls) == 2
    with m.manager.sessions() as db:
        rows = list(db.scalars(select(ModelInvocationRow).order_by(ModelInvocationRow.ordinal)))
        assert [row.state for row in rows] == ["completed", "interrupted"]
        assert all(row.run_id == str(saved.id) for row in rows)


def test_tool_budget_is_shared_across_roles_and_stops_the_ninth_read(models):
    m = models
    calls, reads = [], []

    def respond(request):
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(200, json=chat("Vega explanation after five reads"))
        alias, count = (
            ("vega_hardware_general", 5) if len(calls) == 1 else ("nova_reservations_mine", 4)
        )
        body = tool_response(alias).json()
        source = body["choices"][0]["message"]["tool_calls"][0]
        body["choices"][0]["message"]["tool_calls"] = [
            {**source, "id": f"shared-{len(calls)}-{index}"} for index in range(count)
        ]
        return httpx.Response(200, json=body)

    async def run(runner):
        first, _ = m.service.submit(m.member_actor, ask(m))
        runner.launch(m.member_actor, m.member, first.id)
        await runner.wait(first.id)
        saved = m.service.read_run(m.member_actor, first.id)
        assert saved.state == "interrupted" and saved.error_code == "TOOL_BUDGET_EXHAUSTED"
        assert len(saved.evidence) == 8 and len(saved.role_dialogue.responses) == 1
        assert saved.role_dialogue.responses[0].answer == "Vega explanation after five reads"

    asyncio.run(execute(m, run, respond, tools=tools(m, reads)))
    assert len(calls) == 3 and reads.count("vega.hardware.general") == 5
    assert reads.count("nova.reservations.mine") == 3


def test_current_role_rejects_foreign_tools_forged_sources_and_unfinished_success(models):
    m = models
    run, _ = m.service.submit(m.member_actor, ask(m))
    m.service.claim(m.member_actor, run.id)
    request = ModelRequest(
        instructions="No role changes",
        messages=(ModelMessage(role="user", text="Explain"),),
        tools=(
            ModelTool(name="nova_reservations_mine", description="Foreign role", parameters={}),
        ),
    )
    with pytest.raises(DomainError):
        m.service.begin_invocation(m.member_actor, run.id, 1, request)
    foreign = ModelReadEvidence(
        id=uuid4(), tool="nova.reservations.mine", role_id="nova", read_at=m.clock[0], facts={}
    )
    with pytest.raises(DomainError):
        m.service.record_evidence(m.member_actor, run.id, foreign, expected_owner=m.member)
    with pytest.raises(ValidationError):
        ModelRunDetails(
            role_dialogue=RoleDialogueProgress(
                settings=RoleDialogueSettings(),
                responses=(
                    RoleExplanation(
                        role="vega",
                        answer="Forged",
                        first_ordinal=1,
                        last_ordinal=1,
                        completed_at=m.clock[0],
                        evidence_ids=(foreign.id,),
                    ),
                ),
            ),
            evidence=(foreign,),
        )
    m.service.finish_run(m.member_actor, run.id, expected_owner=m.member, answer="Fake success")
    assert m.service.read_run(m.member_actor, run.id).error_code == "role_explanation_incomplete"


def test_restart_retains_completed_role_and_never_replays_an_uncertain_next_attempt(models):
    m = models
    run, _ = m.service.submit(m.member_actor, ask(m))
    m.service.claim(m.member_actor, run.id)
    request = ModelRequest(
        instructions="Explain only", messages=(ModelMessage(role="user", text="Q"),)
    )
    first = m.service.begin_invocation(m.member_actor, run.id, 1, request)
    m.service.finish_invocation(first, ModelResult(outcome="completed", text="Saved first answer"))
    m.service.complete_role_explanation(
        m.member_actor, run.id, first, "Saved first answer", expected_owner=m.member
    )
    m.service.begin_invocation(m.member_actor, run.id, 2, request)
    assert m.service.recover() == 1 and m.service.recover() == 0
    saved = m.service.read_run(m.member_actor, run.id)
    assert saved.state == "interrupted" and saved.error_code == "process_restarted"
    assert saved.role_dialogue.responses[0].answer == "Saved first answer"
    assert [group.totals.attempts for group in saved.role_usage] == [1, 1]
    assert saved.role_usage[1].totals.interrupted == 1 and saved.role_usage[1].in_progress == 0
    with pytest.raises(DomainError):
        m.service.claim(m.member_actor, run.id)
    with m.manager.sessions() as db:
        attempts = list(db.scalars(select(ModelInvocationRow).order_by(ModelInvocationRow.ordinal)))
        assert [row.state for row in attempts] == ["completed", "interrupted"]


@pytest.mark.parametrize(
    "roles,completed_steps",
    [(("vega", "nova"), 0), (("vega", "lyra", "nova"), 2)],
)
def test_postgres_two_step_finishers_append_the_role_once(
    models, database_url, roles, completed_steps
):
    if not database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL row locking requires the native database")
    m = models
    accepted = ask(m).model_copy(update={"role_dialogue": RoleDialogueSettings(roles=roles)})
    run, _ = m.service.submit(m.member_actor, accepted)
    m.service.claim(m.member_actor, run.id)
    request = ModelRequest(
        instructions="Explain only", messages=(ModelMessage(role="user", text="Q"),)
    )
    for index in range(completed_steps):
        previous = m.service.begin_invocation(m.member_actor, run.id, index + 1, request)
        m.service.finish_invocation(previous, ModelResult(outcome="completed", text="Earlier role"))
        m.service.complete_role_explanation(
            m.member_actor, run.id, previous, "Earlier role", expected_owner=m.member
        )
    attempt = m.service.begin_invocation(m.member_actor, run.id, completed_steps + 1, request)
    m.service.finish_invocation(attempt, ModelResult(outcome="completed", text="One result"))
    barrier = Barrier(2)

    def finish():
        barrier.wait(timeout=5)
        try:
            m.service.complete_role_explanation(
                m.member_actor, run.id, attempt, "One result", expected_owner=m.member
            )
            return "saved"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: finish(), range(2)))
    assert sorted(results) == ["CONFLICT", "saved"]
    saved = m.service.read_run(m.member_actor, run.id)
    assert len(saved.role_dialogue.responses) == completed_steps + 1
    assert (
        tuple(step.role for step in saved.role_dialogue.responses) == roles[: completed_steps + 1]
    )
