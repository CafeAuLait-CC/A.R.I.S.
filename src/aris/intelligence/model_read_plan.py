"""Model-proposed read dependencies use existing services and never carry authority."""

import json
from collections.abc import Callable
from datetime import datetime
from threading import Event
from uuid import uuid4

from pydantic import JsonValue, ValidationError

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import MAX_ARGUMENT_BYTES, FunctionalReadRuntime, ToolName
from aris.intelligence.model_evidence import ModelReadEvidence, ModelReadTask, WorkflowReadOrigin
from aris.intelligence.model_schemas import ModelTool
from aris.intelligence.read_plan import ReadPlan, execute_read_plan

PLAN_NAME = "aris_read_plan"
PLAN_INSTRUCTIONS = """
For related resource reads, you may use aris_read_plan with explicit arguments and dependencies.
Use exact dotted tool names from its schema. A dependency only gates a later read on success;
it does not copy arguments, grant permission, or execute a business change. Do not invent facts
for skipped or unavailable steps. The original eight-step budget also includes skipped steps.
"""
REFERENCE_INSTRUCTIONS = """
To pass a value from a successful earlier read, add explicit references to a dependent task:
"references": {"id": {"task_id": "mine", "path": ["reminders", 0, "id"]}}.
That task must directly depend_on "mine" and omit the same field from call.arguments.
Only JSON fields or bounded array indices can be selected. Missing/null values skip that read.
Use an unambiguous target from authorized facts; ask the user when several targets could match.
Never reference identity or credential inputs. Values do not transfer authority; all tools recheck
the current member's permission. Cancellation or modification previews still require confirmation.
"""
CONDITION_INSTRUCTIONS = """
Dependencies normally require all previous reads to be available. For an explicitly requested
alternative query, set run_when to any_unavailable: it runs only after a declared dependency is
unavailable, not_enabled or input_unavailable, and no dependency was denied, cancelled, skipped
or stopped by the plan's budget/deadline. This is not a condition on busy/idle or unknown metrics.
Fallback steps may only use pure query tools, never change or reminder/reservation preview tools.
The same whole-plan step, fact-byte, identity and cancellation limits still apply.
"""


def plan_tool(registered: frozenset[ToolName]) -> ModelTool:
    schema = ReadPlan.model_json_schema()
    schema["$defs"]["ReadToolCall"]["properties"]["name"]["enum"] = sorted(registered)
    return ModelTool(
        name=PLAN_NAME,
        description="Read related authorized resource facts with explicit task dependencies.",
        parameters=schema,
    )


def parse_model_plan(
    arguments: dict[str, JsonValue],
    registered: frozenset[ToolName],
    remaining_steps: int,
    remaining_bytes: int,
) -> ReadPlan:
    if (
        len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode())
        > MAX_ARGUMENT_BYTES
    ):
        raise DomainError("TOOL_INPUT_TOO_LARGE", "Read plan exceeds the input budget", 422)
    try:
        plan = ReadPlan.model_validate(arguments)
    except ValidationError:
        raise DomainError("TOOL_INPUT_INVALID", "Read plan is invalid", 422) from None
    if any(task.call.name not in registered for task in plan.tasks):
        raise DomainError("TOOL_NOT_ALLOWED", "Read plan contains an unavailable tool", 403)
    if len(plan.tasks) > remaining_steps or remaining_bytes < 1:
        raise DomainError("TOOL_BUDGET_EXHAUSTED", "Read plan exceeds the remaining budget", 429)
    return plan.model_copy(update={"max_fact_bytes": min(plan.max_fact_bytes, remaining_bytes)})


def run_model_plan(
    runtime: FunctionalReadRuntime,
    actor: ExternalCommandActor,
    plan: ReadPlan,
    *,
    clock: Callable[[], datetime],
    cancelled: Event,
    before_task: Callable[[], object],
    workflow: WorkflowReadOrigin | None = None,
) -> tuple[str, tuple[ModelReadEvidence, ...]]:
    plan_id = uuid4()
    result = execute_read_plan(runtime, actor, plan, cancelled=cancelled, before_task=before_task)
    requests = {task.task_id: task for task in plan.tasks}
    evidence = tuple(
        ModelReadEvidence(
            id=uuid4(),
            tool=task.tool,
            role_id=task.role_id,
            read_at=clock(),
            facts=task.fact.facts if task.fact is not None else None,
            error_code=None if task.fact is not None else "READ_PLAN_" + task.state.upper(),
            task=ModelReadTask(
                plan_id=plan_id,
                task_id=task.task_id,
                depends_on=requests[task.task_id].depends_on,
                state=task.state,
                references=requests[task.task_id].references,
                workflow=workflow,
                run_when=requests[task.task_id].run_when,
            ),
        )
        for task in result.tasks
    )
    output = {
        "plan_id": str(plan_id),
        **result.model_dump(mode="json"),
        "evidence_ids": {item.task.task_id: str(item.id) for item in evidence if item.task},
    }
    if workflow is not None:
        output["workflow"] = workflow.model_dump(mode="json")
    return json.dumps(output, ensure_ascii=False, allow_nan=False), evidence
