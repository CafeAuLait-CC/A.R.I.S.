import json
from threading import Event
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.interfaces.members.workflows import workflow_read
from aris.plugins.host import ReadWorkflowHost, RunReadWorkflow
from aris.plugins.manifest import ReadWorkflowManifest, parse_manifest
from tests.test_read_task_plan import ACTOR, Output, runtime


def definition(**changes):
    return ReadWorkflowManifest.model_validate(
        {
            "plugin_id": "plugin.fixture.usage",
            "name": "Own usage",
            "description": "Bounded current-member facts",
            "version": "1.0.0",
            "permissions": ["lyra.usage.mine"],
            "provided_tools": ["plugin.fixture.usage.run"],
            "parameters": [{"name": "node_id", "title": "Node", "default": "node-a"}],
            "steps": [
                {
                    "id": "usage",
                    "capability": "lyra.usage.mine",
                    "arguments": {"node_id": {"source": "parameter", "name": "node_id"}},
                }
            ],
            **changes,
        }
    )


def installed(read, **changes):
    host = ReadWorkflowHost(runtime(read), approved_capabilities=frozenset({"lyra.usage.mine"}))
    item = host.install(definition(**changes), approved_permissions=frozenset({"lyra.usage.mine"}))
    request = RunReadWorkflow(
        plugin_id=item.manifest.plugin_id,
        version=item.manifest.version,
        fingerprint=item.fingerprint,
    )
    return host, request


def test_workflow_result_inputs_use_only_current_successful_dependency_json():
    reads = []

    def read(actor, query):
        assert actor == ACTOR
        reads.append(query.node_id)
        return Output(value="node-b" if query.node_id == "seed" else query.node_id)

    manifest = definition(
        parameters=[],
        steps=[
            {
                "id": "source",
                "capability": "lyra.usage.mine",
                "arguments": {"node_id": {"source": "constant", "value": "seed"}},
            },
            {
                "id": "consumer",
                "capability": "lyra.usage.mine",
                "depends_on": ["source"],
                "arguments": {
                    "node_id": {"source": "task_result", "task_id": "source", "path": ["value"]}
                },
            },
        ],
    )
    host = ReadWorkflowHost(runtime(read), approved_capabilities=frozenset(manifest.permissions))
    item = host.install(manifest, approved_permissions=frozenset(manifest.permissions))
    result = host.execute(
        ACTOR,
        RunReadWorkflow(
            plugin_id=manifest.plugin_id, version=manifest.version, fingerprint=item.fingerprint
        ),
    )
    assert result.state == "completed" and reads == ["seed", "node-b"]
    assert result.tasks[1].fact.facts == {"value": "node-b"}
    raw = manifest.model_dump(mode="json")
    raw["steps"][1]["depends_on"] = []
    with pytest.raises(ValidationError):
        ReadWorkflowManifest.model_validate(raw)


def test_manifest_is_data_only_bounded_and_rejects_ambiguous_or_identity_inputs():
    original = definition().model_dump(mode="json")
    assert parse_manifest(json.dumps(original).encode()).fingerprint == definition().fingerprint
    schema = definition().configuration_schema
    assert schema["additionalProperties"] is False and schema["required"] == []
    for changed in (
        {"entry": "python:evil.run"},
        {"compatible_sdk": 2},
        {"subscriptions": ["vega.sample"]},
        {"migrations": ["001.sql"]},
        {"permissions": ["identity.write"]},
        {"provided_tools": ["identity.delete"]},
        {"max_calls": 9},
        {"timeout_seconds": 9},
        {"configuration_schema": {"type": "object"}},
        {"parameters": [{"name": "owner_id", "title": "Owner"}]},
        {"parameters": [{"name": "node_id", "title": "Node", "choices": ["a"], "default": "b"}]},
        {
            "parameters": [
                {"name": "node_id", "title": "Date", "input_type": "date", "default": "2026-02-30"}
            ]
        },
        {
            "parameters": [
                {"name": "node_id", "title": "Date", "input_type": "date", "max_length": 9}
            ]
        },
        {"steps": [{**original["steps"][0], "depends_on": ["usage"]}]},
        {
            "steps": [
                {
                    **original["steps"][0],
                    "arguments": {"due_at": {"source": "after_minutes", "name": "node_id"}},
                }
            ]
        },
        {
            "permissions": ["nova.reminders.create_preview"],
            "steps": [
                {
                    "id": "reminder",
                    "capability": "nova.reminders.create_preview",
                    "arguments": {"due_at": {"source": "after_minutes", "name": "missing"}},
                }
            ],
        },
        {
            "steps": [
                {
                    **original["steps"][0],
                    "arguments": {"token": {"source": "constant", "value": "x"}},
                }
            ]
        },
        {
            "steps": [
                {
                    **original["steps"][0],
                    "arguments": {"node_id": {"source": "parameter", "name": "other"}},
                }
            ]
        },
    ):
        with pytest.raises(ValidationError):
            ReadWorkflowManifest.model_validate({**original, **changed})
    for body in (b'{"name":"first","name":"last"}', b" " * 65537):
        with pytest.raises(ValueError):
            parse_manifest(body)


def test_registration_requires_explicit_permissions_and_precise_replacement_and_uninstall():
    host, request = installed(lambda *_: Output(value="own"))
    first = host.catalog().workflows[0]
    first.manifest.steps[0].arguments.clear()
    first.configuration_schema.clear()
    assert host.catalog().workflows[0].fingerprint == request.fingerprint
    assert host.execute(ACTOR, request).state == "completed", (
        "Catalog cannot mutate registered code"
    )
    second = definition(version="1.1.0")
    for permissions, replaces, code in (
        (frozenset(), request.fingerprint, "PLUGIN_PERMISSION_NOT_APPROVED"),
        (frozenset({"lyra.usage.mine"}), None, "PLUGIN_CHANGED"),
        (
            frozenset({"lyra.usage.mine", "identity.write"}),
            request.fingerprint,
            "PLUGIN_PERMISSION_NOT_APPROVED",
        ),
    ):
        with pytest.raises(DomainError) as denied:
            host.install(second, approved_permissions=permissions, replaces=replaces)
        assert denied.value.code == code
    host.install(
        second, approved_permissions=frozenset(second.permissions), replaces=request.fingerprint
    )
    with pytest.raises(DomainError) as changed:
        host.execute(ACTOR, request)
    assert changed.value.code == "PLUGIN_CHANGED"
    with pytest.raises(DomainError):
        host.uninstall(request.plugin_id, request.fingerprint)
    host.uninstall(second.plugin_id, second.fingerprint)
    assert host.catalog().workflows == ()
    with pytest.raises(DomainError) as removed:
        host.execute(ACTOR, request)
    assert removed.value.code == "NOT_FOUND"
    builtins = tuple(
        definition(
            plugin_id=f"plugin.fixture.builtin{index}",
            provided_tools=[f"plugin.fixture.builtin{index}.run"],
        )
        for index in range(4)
    )
    for manifest in builtins:
        host.install(manifest, approved_permissions=frozenset(manifest.permissions))
    custom = tuple(
        definition(
            plugin_id=f"plugin.fixture.custom{index}",
            provided_tools=[f"plugin.fixture.custom{index}.run"],
        )
        for index in range(30)
    )
    registry = SimpleNamespace(
        active=lambda actor: tuple(SimpleNamespace(manifest=item) for item in custom)
    )
    combined = workflow_read(host, ACTOR, {"intent": "read_workflow_catalog"}, registry=registry)
    assert {item.manifest.plugin_id for item in combined.workflows} == {
        item.plugin_id for item in (*builtins, *custom)
    }


def test_workflows_use_current_actor_and_recheck_authority_for_each_run():
    seen = []
    permitted = [True]

    def read(actor, query):
        seen.append((actor.subject, actor.request_id, query.node_id))
        if not permitted[0]:
            raise DomainError("PERMISSION_DENIED", "private user diagnostic", 403)
        return Output(value=query.node_id)

    host, request = installed(read)
    result = host.execute(ACTOR, request)
    assert result.tasks[0].fact.facts == {"value": "node-a"}
    assert seen == [(ACTOR.subject, ACTOR.request_id, "node-a")]
    assert result.request_id == ACTOR.request_id and result.attempted_calls == 1
    for parameters in (
        {"owner_id": "other"},
        {"node_id": 123},
        {"node_id": ""},
        {"node_id": "x" * 129},
    ):
        with pytest.raises(DomainError) as invalid:
            host.execute(ACTOR, request.model_copy(update={"parameters": parameters}))
        assert invalid.value.code == "PLUGIN_INPUT_INVALID"
    assert len(seen) == 1
    permitted[0] = False
    denied = host.execute(ACTOR, request)
    assert denied.state == "unavailable" and denied.tasks[0].state == "access_denied"
    assert "private user diagnostic" not in denied.model_dump_json()
    assert len(seen) == 2


def test_workflow_budget_dependency_and_lifecycle_guards_bound_real_tool_calls():
    first = definition().model_dump(mode="json")["steps"][0]
    steps = [first, {**first, "id": "next", "depends_on": ["usage"]}]

    def scenario(mode):
        seen, clock, stop = [], [0.0], Event()

        def read(actor, query):
            seen.append(query.node_id)
            if mode == "deadline":
                clock[0] = 9.0
            elif mode == "cancelled":
                stop.set()
            elif mode == "dependency":
                raise DomainError("PERMISSION_DENIED", "private", 403)
            elif mode == "removed":
                host.uninstall(request.plugin_id, request.fingerprint)
            elif mode == "unexpected":
                raise RuntimeError("secret implementation detail")
            return Output(value="own")

        host, request = installed(
            read,
            steps=steps,
            max_calls=1 if mode == "calls" else 2,
            max_fact_bytes=1 if mode == "bytes" else 131072,
        )
        if mode in {"removed", "unexpected"}:
            with pytest.raises(DomainError) as failed:
                host.execute(ACTOR, request)
            assert failed.value.code == ("NOT_FOUND" if mode == "removed" else "PLUGIN_UNAVAILABLE")
            assert "secret" not in failed.value.message
        else:
            result = host.execute(ACTOR, request, cancelled=stop, deadline_clock=lambda: clock[0])
            expected = {
                "calls": ["available", "budget"],
                "bytes": ["budget", "dependency"],
                "dependency": ["access_denied", "dependency"],
                "deadline": ["deadline", "deadline"],
                "cancelled": ["cancelled", "cancelled"],
            }[mode]
            assert [item.state for item in result.tasks] == expected
            assert result.attempted_calls == 1
        assert seen == ["node-a"]

    for mode in ("calls", "bytes", "deadline", "cancelled", "dependency", "removed", "unexpected"):
        scenario(mode)
