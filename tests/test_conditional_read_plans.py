"""An explicit alternative can replace an unavailable read without renewing authority or limits."""

import asyncio
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.intelligence.functional import ReadToolCall, bind_read_tool
from aris.intelligence.model_evidence import ModelReadEvidence, ModelRunDetails
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.read_plan import ReadPlan, ReadTask, execute_read_plan
from aris.plugins.host import ReadWorkflowHost, RunReadWorkflow
from tests.test_model_read_plans import tool_call
from tests.test_model_workspace import chat, execute, members, models
from tests.test_read_task_plan import ACTOR, Input, Output, runtime, task
from tests.test_read_workflow_plugins import definition

__all__ = ["members", "models"]


def fallback(name="alternate", *, after=("primary",), node="backup"):
    return ReadTask(
        task_id=name,
        role_id="lyra",
        call=ReadToolCall(name="lyra.usage.mine", arguments={"node_id": node}),
        depends_on=after,
        run_when="any_unavailable",
    )


def test_explicit_alternative_uses_current_actor_only_when_primary_is_unavailable():
    for primary in ("available", "unavailable", "denied", "not_enabled"):
        reads = []

        def read(actor, query, reads=reads, primary=primary):
            assert actor == ACTOR
            reads.append(query.node_id)
            if query.node_id == "primary" and primary != "available":
                raise DomainError(
                    "READ_UNAVAILABLE", "private diagnostic", 403 if primary == "denied" else 503
                )
            return Output(value="unknown")

        plan = ReadPlan(
            tasks=(
                fallback(),
                task(
                    "primary", node="primary", role="vega" if primary == "not_enabled" else "lyra"
                ),
            )
        )
        result = execute_read_plan(runtime(read), ACTOR, plan)
        assert [item.task_id for item in result.tasks] == ["alternate", "primary"]
        if primary in {"unavailable", "not_enabled"}:
            assert result.tasks[0].state == "available" and reads[-1] == "backup"
        else:
            assert result.tasks[0].state == "dependency" and reads == ["primary"]
        assert "private diagnostic" not in result.model_dump_json()
        # The returned business value "unknown" does not trigger the alternative.
        assert result.attempted_calls == len(reads)


def test_fallback_does_not_restart_budgets_deadlines_or_cancellation():
    for bound in ("calls", "bytes", "deadline", "cancelled"):
        reads, time, stop = [], [0.0], Event()

        def read(actor, query, reads=reads, time=time, stop=stop, bound=bound):
            reads.append(query.node_id)
            if bound == "deadline":
                time[0] = 9.0
            elif bound == "cancelled":
                stop.set()
            if bound == "calls":
                raise DomainError("READ_UNAVAILABLE", "Not available", 503)
            return Output(value="own")

        plan = ReadPlan(
            tasks=(task("primary"), fallback()),
            max_calls=1 if bound == "calls" else 8,
            max_fact_bytes=1 if bound == "bytes" else 131072,
        )
        result = execute_read_plan(
            runtime(read), ACTOR, plan, clock=lambda time=time: time[0], cancelled=stop
        )
        assert reads == ["node-a"]
        assert result.tasks[1].state == (
            "budget" if bound == "calls" else "dependency" if bound == "bytes" else bound
        )
        assert result.tasks[1].fact is None and result.attempted_calls == 1


def test_mixed_denied_dependency_and_failed_reference_cannot_become_alternative_authority():
    reads = []

    def read(actor, query):
        reads.append(query.node_id)
        raise DomainError(
            "READ_UNAVAILABLE", "Not available", 403 if query.node_id == "denied" else 503
        )

    result = execute_read_plan(
        runtime(read),
        ACTOR,
        ReadPlan(
            tasks=(
                task("primary"),
                task("denied", node="denied"),
                fallback(after=("primary", "denied")),
            )
        ),
    )
    assert result.tasks[-1].state == "dependency" and len(reads) == 2
    reference = ReadTask.model_validate(
        {
            **fallback().model_dump(mode="json"),
            "call": {"name": "lyra.usage.mine"},
            "references": {"node_id": {"task_id": "primary", "path": ["value"]}},
        }
    )
    result = execute_read_plan(runtime(read), ACTOR, ReadPlan(tasks=(task("primary"), reference)))
    assert result.tasks[1].state == "input_unavailable" and result.attempted_calls == 1
    assert reads == ["node-a", "denied", "node-a"]


def test_workflow_sdk_two_declares_conditions_and_old_declarations_remain_exact():
    original = definition()
    assert "run_when" not in original.model_dump_json()
    raw = original.model_dump(mode="json")
    raw["steps"] = [
        {
            "id": "primary",
            "capability": "lyra.usage.mine",
            "arguments": {"node_id": {"source": "constant", "value": "primary"}},
        },
        {
            "id": "alternate",
            "capability": "lyra.usage.mine",
            "arguments": {"node_id": {"source": "constant", "value": "backup"}},
            "depends_on": ["primary"],
            "run_when": "any_unavailable",
        },
    ]
    with pytest.raises(ValidationError):
        type(original).model_validate(raw)
    raw.update(compatible_sdk=2, entry="declarative_read_v2")
    manifest = type(original).model_validate(raw)
    seen = []

    def read(actor, query):
        assert actor == ACTOR
        seen.append(query.node_id)
        if query.node_id == "primary":
            raise DomainError("READ_UNAVAILABLE", "Not available", 503)
        return Output(value="own fact")

    host = ReadWorkflowHost(runtime(read), approved_capabilities=frozenset(manifest.permissions))
    entry = host.install(manifest, approved_permissions=frozenset(manifest.permissions))
    request = RunReadWorkflow(
        plugin_id=manifest.plugin_id, version=manifest.version, fingerprint=entry.fingerprint
    )
    assert host.prepare(request).tasks[1].run_when == "any_unavailable"
    result = host.execute(ACTOR, request)
    assert seen == ["primary", "backup"] and result.tasks[1].fact.facts == {"value": "own fact"}
    assert definition().fingerprint == original.fingerprint
    for change in (
        {"depends_on": []},
        {"call": {"name": "nova.reservations.create_preview"}, "role_id": "nova"},
    ):
        with pytest.raises(ValidationError):
            ReadTask.model_validate({**fallback().model_dump(mode="json"), **change})


def test_model_plan_saves_conditional_sources_and_rejects_forged_results(models):
    m, reads, requests = models, [], []

    def read(actor, query):
        assert actor.subject == m.member_actor.subject
        reads.append(query.node_id)
        if query.node_id == "primary":
            raise DomainError("READ_UNAVAILABLE", "private diagnostic", 503)
        return Output(value="own backup")

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return tool_call(
                "aris_read_plan",
                {
                    "tasks": [
                        task("primary", node="primary").model_dump(mode="json"),
                        fallback().model_dump(mode="json"),
                    ]
                },
            )
        result = json.loads(body["messages"][-1]["content"])
        assert [row["state"] for row in result["tasks"]] == ["unavailable", "available"]
        assert "private diagnostic" not in json.dumps(body)
        return httpx.Response(
            200, json=chat("The backup query is available; the primary is unavailable.")
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="If the primary usage read is unavailable, read the backup.",
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner.wait(view.id)
        saved = m.service.read_run(m.member_actor, view.id)
        assert saved.state == "completed" and len(saved.evidence) == 2
        primary, alternate = saved.evidence
        assert alternate.task.run_when == "any_unavailable"
        assert alternate.facts == {"value": "own backup"}
        assert (
            ModelRunDetails(evidence=saved.evidence).model_dump(mode="json")["evidence"][1]["task"][
                "run_when"
            ]
            == "any_unavailable"
        )
        available = ModelReadEvidence(
            id=primary.id,
            tool=primary.tool,
            role_id=primary.role_id,
            read_at=primary.read_at,
            facts={"value": "own"},
            task=primary.task.model_copy(update={"state": "available"}),
        )
        with pytest.raises(ValidationError):
            ModelRunDetails(evidence=(available, alternate))
        skipped = alternate.model_dump(mode="json")
        skipped.update(facts=None, error_code="READ_PLAN_DEPENDENCY")
        skipped["task"]["state"] = "dependency"
        with pytest.raises(ValidationError):
            ModelRunDetails(evidence=(primary, ModelReadEvidence.model_validate(skipped)))
        with pytest.raises(DomainError):
            m.service.read_run(m.actor, view.id)

    asyncio.run(
        execute(m, run, respond, tools=(bind_read_tool("lyra.usage.mine", Input, Output, read),))
    )
    assert reads == ["primary", "backup"] and len(requests) == 2
