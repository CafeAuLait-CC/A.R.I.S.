"""Model task graphs preserve dependencies, owner authority and the existing shared budget."""

import asyncio
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.intelligence.functional import bind_read_tool
from aris.intelligence.model_evidence import ModelReadEvidence, ModelReadTask, ModelRunDetails
from aris.intelligence.model_read_plan import parse_model_plan
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_workspace_schemas import AskModel
from tests.test_model_workspace import chat, execute, members, models

__all__ = ["members", "models"]


class Input(AccessContract):
    node_id: str = "node-a"


class Output(AccessContract):
    state: str


def task(id, name="vega.hardware.general", *, after=()):
    return {
        "task_id": id,
        "role_id": name.split(".")[0],
        "call": {"name": name, "arguments": {"node_id": "node-a"}},
        "depends_on": after,
    }


def tool_call(name, arguments):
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
                                "id": "call-" + uuid4().hex,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        },
    )


def test_task_plan_preserves_partial_sources_and_single_reads_cannot_break_the_saved_graph(models):
    m, reads, requests = models, [], []
    names = ("vega.hardware.general", "lyra.usage.mine", "nova.reservations.mine")

    def reader(name):
        def read(actor, query):
            assert actor.subject == m.member_actor.subject and query.node_id == "node-a"
            reads.append(name)
            if name == "lyra.usage.mine":
                raise DomainError("PERMISSION_DENIED", "private diagnostic", 403)
            return Output(state="unknown")

        return read

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            assert any(row["function"]["name"] == "aris_read_plan" for row in body["tools"])
            return tool_call(
                "aris_read_plan",
                {
                    "tasks": [
                        task("dependent", names[2], after=("denied",)),
                        task("denied", names[1]),
                        task("independent"),
                    ]
                },
            )
        if len(requests) == 2:
            result = json.loads(body["messages"][-1]["content"])
            assert [row["state"] for row in result["tasks"]] == [
                "dependency",
                "access_denied",
                "available",
            ]
            assert result["attempted_calls"] == 2 and len(result["evidence_ids"]) == 3
            assert "private diagnostic" not in json.dumps(body)
            return tool_call("vega_hardware_general", {"node_id": "node-a"})
        return httpx.Response(
            200, json=chat("Only the hardware state is known; usage is unavailable.")
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Read related facts",
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner.wait(view.id)
        saved = m.service.read_run(m.member_actor, view.id)
        assert saved.state == "completed" and len(saved.evidence) == 4
        first, second, third, last = saved.evidence
        assert first.task.depends_on == ("denied",) and first.facts is None
        assert second.error_code == "READ_PLAN_ACCESS_DENIED" and second.facts is None
        assert third.facts == {"state": "unknown"} and last.task is None
        assert len({row.task.plan_id for row in saved.evidence[:3]}) == 1
        with pytest.raises(DomainError) as denied:
            m.service.read_run(m.actor, view.id)
        assert denied.value.status == 404

    tools = tuple(bind_read_tool(name, Input, Output, reader(name)) for name in names)
    asyncio.run(execute(m, run, respond, tools=tools))
    assert reads == [names[1], names[0], names[0]] and len(requests) == 3


def test_skipped_plan_steps_consume_the_original_eight_step_budget(models):
    m, reads, requests = models, [], []

    def read(actor, query):
        reads.append(query.node_id)
        return Output(state="unknown")

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return tool_call(
                "aris_read_plan",
                {"max_calls": 1, "tasks": [task("step" + str(i)) for i in range(8)]},
            )
        assert "tools" not in body
        result = json.loads(body["messages"][-1]["content"])
        assert result["attempted_calls"] == 1
        assert [row["state"] for row in result["tasks"]] == ["available"] + ["budget"] * 7
        return httpx.Response(
            200, json=chat("One completed query; the remaining steps reached the budget.")
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Use a bounded graph",
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner.wait(view.id)
        saved = m.service.read_run(m.member_actor, view.id)
        assert saved.state == "completed" and len(saved.evidence) == 8

    asyncio.run(
        execute(
            m, run, respond, tools=(bind_read_tool("vega.hardware.general", Input, Output, read),)
        )
    )
    assert reads == ["node-a"] and len(requests) == 2


def test_invalid_graphs_and_incomplete_or_cross_owner_evidence_never_write(models):
    registered = frozenset({"vega.hardware.general"})
    for arguments, code in (
        ({"tasks": [task("a", after=("b",)), task("b", after=("a",))]}, "TOOL_INPUT_INVALID"),
        ({"tasks": [task("a", "nova.reservations.mine")]}, "TOOL_NOT_ALLOWED"),
        ({"tasks": [task("a"), task("b")]}, "TOOL_BUDGET_EXHAUSTED"),
    ):
        with pytest.raises(DomainError) as invalid:
            parse_model_plan(arguments, registered, 1, 1024)
        assert invalid.value.code == code
    m = models
    view, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id, client_request_id=uuid4(), prompt="Atomic evidence"
        ),
    )
    m.service.claim(m.member_actor, view.id)
    evidence = ModelReadEvidence(
        id=uuid4(),
        tool="vega.hardware.general",
        role_id="vega",
        read_at=m.clock[0],
        facts={"state": "unknown"},
        task=ModelReadTask(
            plan_id=uuid4(), task_id="child", depends_on=("missing",), state="available"
        ),
    )
    with m.manager.sessions() as db:
        before = db.get(ModelRunRow, str(view.id)).result_details
    with pytest.raises(ValidationError):
        m.service.record_evidence_batch(
            m.member_actor, view.id, (evidence,), expected_owner=m.member
        )
    valid = evidence.model_copy(
        update={"task": evidence.task.model_copy(update={"depends_on": ()})}
    )
    with pytest.raises(DomainError) as other:
        m.service.record_evidence_batch(m.actor, view.id, (valid,), expected_owner=m.member)
    assert other.value.status == 403
    with m.manager.sessions() as db:
        assert db.get(ModelRunRow, str(view.id)).result_details == before
    with pytest.raises(ValidationError):
        ModelRunDetails(purpose="vega", evidence=(valid,))


def test_cancelling_during_a_plan_does_not_start_its_next_read(models, monkeypatch):
    import aris.intelligence.model_executor as module

    m, reads = models, []
    entered, release, finished = Event(), Event(), Event()
    original = module.run_model_plan

    def wrapped(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(module, "run_model_plan", wrapped)

    def read(actor, query):
        reads.append(query.node_id)
        entered.set()
        assert release.wait(5)
        return Output(state="unknown")

    def respond(request):
        return tool_call(
            "aris_read_plan", {"tasks": [task("first"), task("second", after=("first",))]}
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id, client_request_id=uuid4(), prompt="Cancel a graph"
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await runner.cancel(m.member_actor, view.id)
            await runner.wait(view.id)
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 3)
        saved = m.service.read_run(m.member_actor, view.id)
        assert saved.state == "cancelled" and not saved.evidence

    asyncio.run(
        execute(
            m, run, respond, tools=(bind_read_tool("vega.hardware.general", Input, Output, read),)
        )
    )
    assert reads == ["node-a"]
