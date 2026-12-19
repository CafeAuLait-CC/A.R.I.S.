"""Model queries retain current registry, original roles and per-turn budgets."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.intelligence.functional import TOOL_ROLES, FunctionalReadRuntime, bind_read_tool
from aris.intelligence.model_evidence import ModelRunDetails
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_schemas import MAX_TOOL_DEFINITIONS
from aris.intelligence.model_transport import ModelTransport
from aris.intelligence.model_workflows import WORKFLOW_TOOL
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.read_plan import execute_read_plan
from aris.interfaces.usage.personal_daily import PersonalDailyQuery, PersonalDailySummary
from aris.interfaces.usage.personal_weekly import PersonalWeeklyQuery, PersonalWeeklySummary
from aris.plugins.builtins import built_in_manifests
from aris.plugins.model_queries import ApprovedQueryWorkflows
from aris.plugins.registry_schemas import ChangeReadWorkflowState
from aris.plugins.registry_service import ReadWorkflowRegistry
from tests.test_member_portal_core import members as members
from tests.test_model_read_plans import tool_call
from tests.test_model_workspace import chat
from tests.test_model_workspace import models as models
from tests.test_read_task_plan import Input, Output, runtime
from tests.test_read_workflow_plugins import definition
from tests.test_workflow_registry import context, request


@pytest.mark.parametrize("period", ("day", "week"))
def test_saved_personal_reports_can_be_captured_as_approved_queries_without_owner_inputs(
    models, period
):
    m, reads, sent = models, [], []
    daily = period == "day"
    name = "lyra.reports.daily.mine" if daily else "lyra.reports.weekly.mine"
    input_type = PersonalDailyQuery if daily else PersonalWeeklyQuery
    output_type = PersonalDailySummary if daily else PersonalWeeklySummary
    parameters = {"node_id": "node-a", period: "2026-11-16"}

    def read(actor, query):
        assert actor == m.member_actor and query.node_id == "node-a"
        reads.append(query)
        extra = (
            {"timezone": None, "source": "not_saved", "original": None, "version": None}
            if daily
            else {}
        )
        return output_type(
            **query.model_dump(), state="not_saved", report=None, read_at=m.clock[0], **extra
        )

    tools = FunctionalReadRuntime((bind_read_tool(name, input_type, output_type, read),))
    registry = ReadWorkflowRegistry(
        m.manager.sessions, m.manager.administration.namespace, clock=lambda: m.clock[0]
    )
    adapter = ApprovedQueryWorkflows(registry, tools)
    management = registry.management(m.actor)
    assert len(management.builtins) == 14 and len(management.approved_capabilities) == 12
    assert {"lyra.reports.daily.mine", "lyra.reports.weekly.mine"} <= set(
        management.approved_capabilities
    )
    assert "lyra.reports.weekly.node" not in management.approved_capabilities
    captured = adapter.capture(m.member_actor, frozenset({name}))
    arguments = {"workflow_id": "plugin.aris.personal_saved_" + period, "parameters": parameters}
    assert captured is not None
    with pytest.raises(DomainError) as limited:
        captured.prepare(arguments, 0, 1024)
    assert limited.value.code == "TOOL_BUDGET_EXHAUSTED" and not reads
    with pytest.raises(DomainError):
        captured.prepare(
            {**arguments, "parameters": {**parameters, "owner_id": str(m.admin)}}, 8, 131072
        )
    assert not reads
    for invalid_date in ("2026-02-30", "20261116", "2026-11-16T00:00:00Z"):
        with pytest.raises(DomainError) as invalid:
            captured.prepare(
                {**arguments, "parameters": {**parameters, period: invalid_date}}, 8, 131072
            )
        assert invalid.value.code == "PLUGIN_INPUT_INVALID" and not reads

    def respond(request_):
        body = json.loads(request_.content)
        sent.append(body)
        if len(sent) == 1:
            assert WORKFLOW_TOOL in {item["function"]["name"] for item in body["tools"]}
            return tool_call(WORKFLOW_TOOL, arguments)
        returned = json.loads(body["messages"][-1]["content"])
        assert returned["attempted_calls"] == 1 and returned["tasks"][0]["state"] == "available"
        return httpx.Response(200, json=chat("The saved report is not available."))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            runner = ModelExecutor(m.service, tools, ModelTransport(client), workflows=adapter)
            await runner.start()
            try:
                view, _ = m.service.submit(
                    m.member_actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="Read my saved report",
                    ),
                )
                runner.launch(m.member_actor, m.member, view.id)
                await runner.wait(view.id)
                return m.service.read_run(m.member_actor, view.id)
            finally:
                await runner.close()

    saved = asyncio.run(run())
    assert saved.state == "completed" and len(reads) == 1 and len(sent) == 2
    assert len(saved.evidence) == 1 and saved.evidence[0].tool == name
    assert saved.evidence[0].facts["state"] == "not_saved"
    assert saved.evidence[0].facts["report"] is None
    assert saved.evidence[0].task.workflow.plugin_id == arguments["workflow_id"]
    with pytest.raises(DomainError):
        m.service.read_run(m.actor, saved.id)


def declaration():
    return definition(
        name="Workspace usage pair",
        steps=[
            {
                "id": "source",
                "capability": "lyra.usage.mine",
                "arguments": {"node_id": {"source": "parameter", "name": "node_id"}},
            },
            {
                "id": "selected",
                "capability": "lyra.usage.mine",
                "depends_on": ["source"],
                "arguments": {
                    "node_id": {"source": "task_result", "task_id": "source", "path": ["value"]}
                },
            },
        ],
    )


def installed(m, read):
    tools = runtime(read)
    registry = ReadWorkflowRegistry(
        m.manager.sessions, m.manager.administration.namespace, clock=lambda: m.clock[0]
    )
    manifest = declaration()
    with m.manager.sessions.begin() as db:
        registry.change(db, context(m.admin), request(manifest))
    return tools, registry, manifest, ApprovedQueryWorkflows(registry, tools)


@pytest.mark.parametrize("extra_call", (False, True))
def test_full_registered_catalogue_keeps_query_workflows_and_the_shared_eight_read_budget(
    models, extra_call
):
    m, reads, sent = models, [], []

    def read(actor, query):
        assert actor == m.member_actor
        reads.append(query.node_id)
        return Output(value="node-b")

    _, registry, manifest, _ = installed(m, read)
    tools = FunctionalReadRuntime(
        tuple(bind_read_tool(name, Input, Output, read) for name in TOOL_ROLES)
    )
    adapter = ApprovedQueryWorkflows(registry, tools)

    def respond(request_):
        body = json.loads(request_.content)
        sent.append(body)
        if len(sent) == 1:
            aliases = {item["function"]["name"] for item in body["tools"]}
            assert aliases == {
                *(name.replace(".", "_") for name in TOOL_ROLES),
                "aris_read_plan",
                WORKFLOW_TOOL,
            }
            assert len(body["tools"]) == len(aliases) == len(TOOL_ROLES) + 2 <= MAX_TOOL_DEFINITIONS
            calls = [
                (
                    WORKFLOW_TOOL,
                    {"workflow_id": manifest.plugin_id, "parameters": {}},
                ),
                *(("vega_hardware_general", {"node_id": "node-a"}) for _ in range(6)),
            ]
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
                                        "id": "read-" + str(index),
                                        "type": "function",
                                        "function": {
                                            "name": name,
                                            "arguments": json.dumps(arguments),
                                        },
                                    }
                                    for index, (name, arguments) in enumerate(calls)
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                },
            )
        assert len(reads) == 8 and not body.get("tools")
        if extra_call:
            return tool_call("vega_hardware_general", {"node_id": "node-a"})
        return httpx.Response(200, json=chat("The authorized saved query completed."))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            runner = ModelExecutor(m.service, tools, ModelTransport(client), workflows=adapter)
            await runner.start()
            try:
                row, _ = m.service.submit(
                    m.member_actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="Read my approved query and six hardware observations",
                    ),
                )
                runner.launch(m.member_actor, m.member, row.id)
                await runner.wait(row.id)
                return m.service.read_run(m.member_actor, row.id)
            finally:
                await runner.close()

    saved = asyncio.run(run())
    assert saved.state == ("failed" if extra_call else "completed")
    assert len(sent) == 2 and len(reads) == 8
    assert len(saved.evidence) == 8
    assert saved.evidence[0].task.workflow.plugin_id == manifest.plugin_id
    assert len({item.id for item in saved.evidence}) == 8
    if extra_call:
        assert saved.error_code == "invalid_response" and saved.answer == ""
    else:
        assert saved.answer == "The authorized saved query completed."


def test_captured_queries_recheck_current_registry_inputs_permissions_and_remaining_budget(models):
    m, reads = models, []

    def read(actor, query):
        assert actor == m.member_actor
        reads.append(query.node_id)
        if query.node_id == "private":
            raise DomainError("PERMISSION_DENIED", "Private diagnostic", 403)
        return Output(value="node-b")

    tools, registry, manifest, adapter = installed(m, read)
    captured = adapter.capture(m.member_actor, frozenset({"lyra.usage.mine"}))
    assert captured is not None and len(captured.tool.model_dump_json().encode()) <= 16384
    query = {"workflow_id": manifest.plugin_id, "parameters": {"node_id": "node-a"}}
    prepared = captured.prepare(query, 8, 131072)
    assert prepared.origin.revision == 1 and prepared.origin.fingerprint == manifest.fingerprint
    result = execute_read_plan(tools, m.member_actor, prepared.plan, before_task=prepared.guard)
    assert reads == ["node-a", "node-b"]
    assert all(task.state == "available" for task in result.tasks)
    for changed, steps, status in (
        ({**query, "parameters": {"owner_id": str(m.admin)}}, 8, 422),
        ({**query, "parameters": {"node_id": 7}}, 8, 422),
        ({**query, "workflow_id": "plugin.unknown.query"}, 8, 403),
        (query, 1, 429),
    ):
        with pytest.raises(DomainError) as denied:
            captured.prepare(changed, steps, 131072)
        assert denied.value.status == status
    assert reads == ["node-a", "node-b"]
    private = captured.prepare({**query, "parameters": {"node_id": "private"}}, 8, 131072)
    denied = execute_read_plan(tools, m.member_actor, private.plan, before_task=private.guard)
    assert [item.state for item in denied.tasks] == ["access_denied", "dependency"]
    # Even when original preview tools exist, the model's declaration adapter excludes them.
    preview = next(
        item for item in built_in_manifests() if "nova.reminders.create_preview" in item.permissions
    )
    preview = preview.model_copy(
        update={
            "plugin_id": "plugin.fixture.preview",
            "provided_tools": ("plugin.fixture.preview.run",),
        }
    )
    with m.manager.sessions.begin() as db:
        registry.change(db, context(m.admin), request(preview))
    catalog = adapter.capture(m.member_actor, frozenset(TOOL_ROLES))
    assert preview.plugin_id not in catalog.tool.model_dump_json()
    with m.manager.sessions.begin() as db:
        registry.change(
            db, context(m.admin), request(manifest.model_copy(update={"version": "1.1.0"}), 1)
        )
    with pytest.raises(DomainError) as changed:
        prepared.guard()
    assert changed.value.code == "PLUGIN_CHANGED"
    latest = adapter.capture(m.member_actor, frozenset({"lyra.usage.mine"})).prepare(
        query, 8, 131072
    )
    assert latest.origin.revision == 2
    with m.manager.sessions.begin() as db:
        registry.change(
            db,
            context(m.admin),
            ChangeReadWorkflowState(
                plugin_id=manifest.plugin_id, expected_revision=2, state="disabled"
            ),
        )
    with pytest.raises(DomainError):
        latest.guard()
    remaining = adapter.capture(m.member_actor, frozenset({"lyra.usage.mine"}))
    assert remaining is None or manifest.plugin_id not in remaining.tool.model_dump_json()


@pytest.mark.parametrize("mode", ("resources", "chat", "nova", "catalog_failure"))
def test_model_queries_save_sources_and_other_modes_keep_original_tools(models, mode):
    m, reads, sent = models, [], []

    def read(actor, query):
        assert actor == m.member_actor
        reads.append(query.node_id)
        return Output(value="node-b")

    tools, registry, manifest, adapter = installed(m, read)
    if mode == "catalog_failure":
        registry.active = lambda *_: (_ for _ in ()).throw(
            DomainError("UNAVAILABLE", "Hidden", 503)
        )

    def respond(request_):
        body = json.loads(request_.content)
        sent.append(body)
        names = {item["function"]["name"] for item in body.get("tools", ())}
        if mode != "resources":
            assert WORKFLOW_TOOL not in names
            return httpx.Response(200, json=chat("Original tools retained"))
        if len(sent) == 1:
            assert WORKFLOW_TOOL in names and len(names) <= 16
            return tool_call(WORKFLOW_TOOL, {"workflow_id": manifest.plugin_id, "parameters": {}})
        output = json.loads(body["messages"][-1]["content"])
        assert (
            output["attempted_calls"] == 2
            and output["workflow"]["fingerprint"] == manifest.fingerprint
        )
        assert [row["state"] for row in output["tasks"]] == ["available", "available"]
        return httpx.Response(200, json=chat("Captured query completed"))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            runner = ModelExecutor(m.service, tools, ModelTransport(client), workflows=adapter)
            await runner.start()
            try:
                row, _ = m.service.submit(
                    m.member_actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="Read my saved query",
                        purpose="resources" if mode == "catalog_failure" else mode,
                    ),
                )
                runner.launch(m.member_actor, m.member, row.id)
                await runner.wait(row.id)
                return m.service.read_run(m.member_actor, row.id)
            finally:
                await runner.close()

    saved = asyncio.run(run())
    assert saved.state == "completed"
    if mode == "resources":
        assert reads == ["node-a", "node-b"] and len(saved.evidence) == 2
        assert all(item.task.workflow.plugin_id == manifest.plugin_id for item in saved.evidence)
        assert saved.evidence[1].task.references["node_id"].task_id == "source"
        raw = ModelRunDetails(purpose="resources", evidence=saved.evidence).model_dump(mode="json")
        raw["evidence"][1]["task"]["workflow"]["version"] = "9.0.0"
        with pytest.raises(ValidationError):
            ModelRunDetails.model_validate(raw)
        raw["evidence"][1]["task"]["workflow"]["version"] = manifest.version
        raw["evidence"][1].update(tool="nova.reminders.create_preview", role_id="nova")
        with pytest.raises(ValidationError):
            ModelRunDetails.model_validate(raw)
    else:
        assert not reads and not saved.evidence
