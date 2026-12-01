from threading import Event

import pytest
from pydantic import JsonValue, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolCall, bind_read_tool
from aris.intelligence.read_plan import ReadPlan, ReadTask, execute_read_plan

ACTOR = ExternalCommandActor(
    subject={"provider": "slack", "namespace": "test-workspace", "external_id": "test-member"},
    request_id="read-plan-test",
)


class Input(AccessContract):
    node_id: str


class Output(AccessContract):
    value: str


def task(name, *, role="lyra", after=(), node="node-a"):
    tool = {"lyra": "lyra.usage.mine", "vega": "vega.hardware.general"}[role]
    return ReadTask(
        task_id=name,
        role_id=role,
        call=ReadToolCall(name=tool, arguments={"node_id": node}),
        depends_on=after,
    )


def runtime(read):
    return FunctionalReadRuntime((bind_read_tool("lyra.usage.mine", Input, Output, read),))


@pytest.mark.parametrize(
    "invalid",
    [
        "duplicate",
        "missing",
        "cycle",
        "self",
        "role",
        "unbounded",
        "no_reference_dependency",
        "static_overlap",
        "identity_reference",
        "attribute_path",
        "negative_index",
        "boolean_index",
    ],
)
def test_plan_rejects_invalid_delegation_before_tools_run(invalid):
    first = task("first")
    with pytest.raises(ValidationError):
        match invalid:
            case "duplicate":
                ReadPlan(tasks=(first, first))
            case "missing":
                ReadPlan(tasks=(task("first", after=("absent",)),))
            case "cycle":
                ReadPlan(tasks=(task("first", after=("second",)), task("second", after=("first",))))
            case "self":
                ReadPlan(tasks=(task("first", after=("first",)),))
            case "role":
                ReadTask(task_id="bad", role_id="nova", call=first.call)
            case "unbounded":
                ReadPlan(tasks=(first,), max_calls=9)
            case _:
                reference = {"task_id": "first", "path": ["value"]}
                field = "owner_id" if invalid == "identity_reference" else "node_id"
                if invalid in {"attribute_path", "negative_index", "boolean_index"}:
                    reference["path"] = {
                        "attribute_path": ["__class__"],
                        "negative_index": ["value", -1],
                        "boolean_index": ["value", True],
                    }[invalid]
                child = ReadTask(
                    task_id="child",
                    role_id="lyra",
                    call=ReadToolCall(
                        name="lyra.usage.mine",
                        arguments={"node_id": "static"} if invalid == "static_overlap" else {},
                    ),
                    depends_on=() if invalid == "no_reference_dependency" else ("first",),
                    references={field: reference},
                )
                ReadPlan(tasks=(first, child))


@pytest.mark.parametrize(
    "value",
    ["node-b", None, "missing", "z" * 17000, "denied", "cancel"],
    ids=["copied", "null", "missing", "over-budget", "permission", "cancelled"],
)
def test_result_references_select_current_json_without_transferring_authority(value):
    class Source(AccessContract):
        payload: JsonValue

    seen, stop = [], Event()

    def source(actor, query):
        assert actor == ACTOR
        if value == "cancel":
            stop.set()
        return Source(payload={"nodes": [] if value == "missing" else [{"id": value}]})

    def consume(actor, query):
        assert actor == ACTOR
        seen.append(query.node_id)
        if query.node_id == "denied":
            raise DomainError("PERMISSION_DENIED", "A source value is not authority", 403)
        return Output(value=query.node_id)

    tools = FunctionalReadRuntime(
        (
            bind_read_tool("vega.hardware.general", Input, Source, source),
            bind_read_tool("lyra.usage.mine", Input, Output, consume),
        )
    )
    plan = ReadPlan(
        tasks=(
            task("source", role="vega"),
            ReadTask(
                task_id="consumer",
                role_id="lyra",
                call=ReadToolCall(name="lyra.usage.mine"),
                depends_on=("source",),
                references={
                    "node_id": {"task_id": "source", "path": ["payload", "nodes", 0, "id"]}
                },
            ),
            task("independent", node="independent"),
        )
    )
    result = execute_read_plan(tools, ACTOR, plan, cancelled=stop)
    child = result.tasks[1]
    if value == "cancel":
        assert child.state == "cancelled" and not seen and result.attempted_calls == 1
    else:
        expected = (
            "available"
            if value == "node-b"
            else "access_denied"
            if value == "denied"
            else "input_unavailable"
        )
        assert child.state == expected and "independent" in seen
        assert result.attempted_calls == (3 if value in {"node-b", "denied"} else 2)
        if child.fact is not None:
            assert child.fact.facts == {"value": "node-b"}
            assert child.fact.request_id == ACTOR.request_id


def test_plan_orders_dependencies_and_preserves_fact_subject_and_request():
    seen = []

    def read(actor, query):
        seen.append((actor.subject, actor.request_id, query.node_id))
        return Output(value=query.node_id)

    plan = ReadPlan(tasks=(task("second", after=("first",), node="node-b"), task("first")))
    result = execute_read_plan(runtime(read), ACTOR, plan)
    assert [row[2] for row in seen] == ["node-a", "node-b"]
    assert all(row[:2] == (ACTOR.subject, ACTOR.request_id) for row in seen)
    assert [row.task_id for row in result.tasks] == ["second", "first"]
    assert all(
        row.state == "available" and row.fact.request_id == ACTOR.request_id for row in result.tasks
    )
    assert result.request_id == ACTOR.request_id and result.attempted_calls == 2
    assert result.returned_fact_bytes == sum(
        len(row.fact.model_dump_json().encode()) for row in result.tasks
    )
    # Another execution starts a separate session and does not reuse cached authority/facts.
    execute_read_plan(runtime(read), ACTOR, plan)
    assert len(seen) == 4


def test_denied_dependency_skips_descendants_but_independent_role_continues():
    seen = []

    def read(actor, query):
        seen.append(query.node_id)
        if query.node_id == "denied":
            raise DomainError("PERMISSION_DENIED", "private diagnostic", 403)
        return Output(value="own fact")

    plan = ReadPlan(
        tasks=(
            task("denied", node="denied"),
            task("child", after=("denied",)),
            task("own"),
            task("hardware", role="vega"),
        )
    )
    result = execute_read_plan(runtime(read), ACTOR, plan)
    assert [row.state for row in result.tasks] == [
        "access_denied",
        "dependency",
        "available",
        "not_enabled",
    ]
    assert seen == ["denied", "node-a"] and result.attempted_calls == 2
    assert "private diagnostic" not in result.model_dump_json()


@pytest.mark.parametrize("budget", ["calls", "bytes", "deadline", "cancelled"])
def test_plan_budgets_and_cancellation_discard_late_results_and_prevent_more_calls(budget):
    time = [0.0]
    cancelled = Event()
    seen = []

    def read(actor, query):
        seen.append(query.node_id)
        if budget == "deadline":
            time[0] = 9.0
        elif budget == "cancelled":
            cancelled.set()
        return Output(value="own fact")

    plan = ReadPlan(
        tasks=(task("first"), task("second")),
        max_calls=1 if budget == "calls" else 2,
        max_fact_bytes=1 if budget == "bytes" else 131072,
    )
    result = execute_read_plan(
        runtime(read), ACTOR, plan, clock=lambda: time[0], cancelled=cancelled
    )
    if budget == "calls":
        assert [row.state for row in result.tasks] == ["available", "budget"]
    elif budget == "bytes":
        assert [row.state for row in result.tasks] == ["budget", "budget"]
        assert result.returned_fact_bytes == 0
    else:
        assert all(row.state == budget and row.fact is None for row in result.tasks)
        assert seen == ["node-a"]
    assert result.attempted_calls == len(seen)
    cancelled.set()
    stopped = execute_read_plan(runtime(read), ACTOR, plan, cancelled=cancelled)
    assert stopped.attempted_calls == 0 and all(row.state == "cancelled" for row in stopped.tasks)


def test_mutated_plan_is_revalidated_and_cannot_acquire_another_role():
    calls = []
    graph = ReadPlan(tasks=(task("first"),))
    graph.tasks[0].call.arguments["owner_id"] = "another-member"
    # Tool input schema rejects authority injected through mutable arguments.
    result = execute_read_plan(runtime(lambda *args: calls.append(args)), ACTOR, graph)
    assert result.tasks[0].state == "unavailable" and not calls
    forged = graph.model_copy(
        update={"tasks": (graph.tasks[0].model_copy(update={"role_id": "nova"}),)}
    )
    with pytest.raises(ValidationError):
        execute_read_plan(runtime(lambda *args: calls.append(args)), ACTOR, forged)
    assert not calls
