"""The model receives the original current-owner quota result, never an inferred balance."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from aris.apps.composition.functional_reads import build_functional_reads
from aris.intelligence.conversation_purpose import allows_tool
from aris.intelligence.model_executor import QUOTA_INSTRUCTIONS, ModelExecutor
from aris.intelligence.model_transport import ModelTransport
from aris.intelligence.model_workspace_schemas import AskModel
from aris.modules.nova.current_policy_usage import CurrentUsageNode
from aris.modules.nova.own_policy_usage import OwnPolicyUsage, OwnPolicyUsageService
from tests.test_model_read_plans import tool_call
from tests.test_model_workspace import chat, members, models

__all__ = ["members", "models"]


def test_resource_plan_reads_original_personal_quota_and_preserves_missing_policy(models):
    m, requests = models, []
    service = OwnPolicyUsageService(
        m.manager.sessions,
        m.manager.administration.namespace,
        "fixture-policy",
        (
            CurrentUsageNode(
                node_id="node-a",
                expected_timing_fingerprint="c" * 64,
                expected_posting_configuration_fingerprint="d" * 64,
            ),
        ),
        SimpleNamespace(model_totals=lambda *_: pytest.fail("No policy must not read usage")),
        clock=lambda: m.clock[0],
    )
    runtime = build_functional_reads(quota=service)
    expected = service.read_external(m.member_actor, "node-a")
    assert allows_tool("resources", "nova.quota.mine") and allows_tool("nova", "nova.quota.mine")
    assert not any(allows_tool(purpose, "nova.quota.mine") for purpose in ("chat", "vega", "lyra"))

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert QUOTA_INSTRUCTIONS.strip() in body["messages"][0]["content"]
        if len(requests) == 1:
            assert {row["function"]["name"] for row in body["tools"]} == {
                "nova_quota_mine",
                "aris_read_plan",
            }
            return tool_call(
                "aris_read_plan",
                {
                    "tasks": [
                        {
                            "task_id": "quota",
                            "role_id": "nova",
                            "call": {"name": "nova.quota.mine", "arguments": {"node_id": "node-a"}},
                        }
                    ]
                },
            )
        facts = json.loads(body["messages"][-1]["content"])["tasks"][0]["fact"]["facts"]
        assert OwnPolicyUsage.model_validate(facts) == expected
        assert facts["state"] == "not_selected" and facts["remaining_gpu_seconds"] is None
        assert facts["recorded_weighted_gpu_seconds"] is None and not facts["admission_authorized"]
        return httpx.Response(
            200, json=chat("No selected policy; remaining quota is not assessed.")
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            runner = ModelExecutor(m.service, runtime, ModelTransport(client))
            await runner.start()
            try:
                view, _ = m.service.submit(
                    m.member_actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="Read my current quota for node-a",
                    ),
                )
                runner.launch(m.member_actor, m.member, view.id)
                await runner.wait(view.id)
                saved = m.service.read_run(m.member_actor, view.id)
                assert saved.state == "completed" and len(saved.evidence) == 1
                evidence = saved.evidence[0]
                assert evidence.tool == "nova.quota.mine" and evidence.role_id == "nova"
                assert evidence.facts == expected.model_dump(mode="json")
                assert evidence.task is not None and evidence.task.state == "available"
                assert len(requests) == 2
            finally:
                await runner.close()

    asyncio.run(run())
