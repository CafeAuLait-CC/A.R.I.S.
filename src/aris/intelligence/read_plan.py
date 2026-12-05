"""Server-owned read plans with explicit dependencies and one shared budget."""

import json
from collections.abc import Callable
from threading import Event
from time import monotonic
from typing import Literal, cast

from pydantic import Field, model_validator

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import (
    MAX_ARGUMENT_BYTES,
    MAX_FACT_BYTES,
    MAX_TOOL_CALLS,
    TOOL_ROLES,
    FunctionalReadRuntime,
    FunctionalReadSession,
    ReadToolCall,
    ReadToolFact,
    RoleId,
    ToolName,
)
from aris.intelligence.read_conditions import (
    FALLBACK_QUERY_TOOLS,
    DependencyMode,
    dependency_matches,
)
from aris.intelligence.read_references import (
    RESERVED_TARGETS,
    ReadReference,
    ReferenceName,
    ReferenceUnavailable,
    select_reference,
)

TaskState = Literal[
    "available",
    "not_enabled",
    "access_denied",
    "unavailable",
    "deadline",
    "budget",
    "dependency",
    "cancelled",
    "input_unavailable",
]


class ReadTask(AccessContract):
    task_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    role_id: RoleId
    call: ReadToolCall
    depends_on: tuple[str, ...] = Field(default=(), max_length=MAX_TOOL_CALLS)
    references: dict[ReferenceName, ReadReference] = Field(
        default_factory=dict, max_length=16, exclude_if=lambda value: not value
    )
    run_when: DependencyMode = Field(
        default="all_available", exclude_if=lambda value: value == "all_available"
    )

    @model_validator(mode="after")
    def role_owns_tool(self) -> "ReadTask":
        if TOOL_ROLES.get(cast(ToolName, self.call.name)) != self.role_id:
            raise ValueError("Read task requires its tool's owning role")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError("Task dependencies must be unique")
        if self.run_when != "all_available" and (
            not self.depends_on or self.call.name not in FALLBACK_QUERY_TOOLS
        ):
            raise ValueError("A fallback needs declared dependencies and a pure query tool")
        if (
            set(self.references) & (set(self.call.arguments) | RESERVED_TARGETS)
            or len(self.references) + len(self.call.arguments) > 16
            or any(ref.task_id not in self.depends_on for ref in self.references.values())
        ):
            raise ValueError("Result references require distinct inputs and direct dependencies")
        return self


class ReadPlan(AccessContract):
    tasks: tuple[ReadTask, ...] = Field(min_length=1, max_length=MAX_TOOL_CALLS)
    max_calls: int = Field(default=MAX_TOOL_CALLS, ge=1, le=MAX_TOOL_CALLS, strict=True)
    max_fact_bytes: int = Field(
        default=131072, ge=1, le=MAX_FACT_BYTES * MAX_TOOL_CALLS, strict=True
    )
    timeout_seconds: int = Field(default=8, ge=1, le=30, strict=True)

    @model_validator(mode="after")
    def acyclic(self) -> "ReadPlan":
        ids = {task.task_id for task in self.tasks}
        if len(ids) != len(self.tasks):
            raise ValueError("Read tasks must have unique IDs")
        if any(set(task.depends_on) - ids for task in self.tasks):
            raise ValueError("Read task references an unknown dependency")
        self.ordered_tasks()
        return self

    def ordered_tasks(self) -> tuple[ReadTask, ...]:
        completed: set[str] = set()
        ordered: list[ReadTask] = []
        while len(ordered) != len(self.tasks):
            ready = tuple(
                task
                for task in self.tasks
                if task.task_id not in completed and set(task.depends_on) <= completed
            )
            if not ready:
                raise ValueError("Read task dependencies contain a cycle")
            ordered.extend(ready)
            completed.update(task.task_id for task in ready)
        return tuple(ordered)


class ReadTaskResult(AccessContract):
    task_id: str
    role_id: RoleId
    tool: ToolName
    state: TaskState
    fact: ReadToolFact | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def fact_matches_task(self) -> "ReadTaskResult":
        if (self.state == "available") != (self.fact is not None):
            raise ValueError("Only available tasks have facts")
        if self.fact is not None and (
            self.fact.tool != self.tool or self.fact.role_id != self.role_id
        ):
            raise ValueError("Task result must reference the owning tool and role")
        return self


class ReadPlanResult(AccessContract):
    request_id: str
    tasks: tuple[ReadTaskResult, ...]
    attempted_calls: int
    returned_fact_bytes: int


def execute_read_plan(
    runtime: FunctionalReadRuntime,
    actor: ExternalCommandActor,
    plan: ReadPlan,
    *,
    clock: Callable[[], float] = monotonic,
    cancelled: Event | None = None,
    before_task: Callable[[], object] | None = None,
) -> ReadPlanResult:
    """Execute trusted code's plan. Dependencies gate calls, never carry new authority.

    A deadline discards a late result and prevents further calls; it does not
    interrupt a domain transaction already in progress. Domains retain their
    own database deadlines. No detached background tool threads are created.
    """
    plan = ReadPlan.model_validate(plan.model_dump(mode="json"))
    actor = ExternalCommandActor.model_validate(actor.model_dump(mode="json"))
    deadline = clock() + plan.timeout_seconds
    outcomes: dict[str, ReadTaskResult] = {}
    sessions: dict[RoleId, FunctionalReadSession] = {}
    calls = 0
    returned_bytes = 0
    for task in plan.ordered_tasks():
        if before_task is not None:
            before_task()
        state: TaskState = "available"
        fact: ReadToolFact | None = None
        if cancelled is not None and cancelled.is_set():
            state = "cancelled"
        elif clock() >= deadline:
            state = "deadline"
        elif not dependency_matches(
            task.run_when, (outcomes[parent].state for parent in task.depends_on)
        ):
            state = "dependency"
        elif calls == plan.max_calls:
            state = "budget"
        else:
            if task.role_id not in sessions:
                sessions[task.role_id] = runtime.open_session(
                    task.role_id, actor, max_calls=plan.max_calls
                )
            session = sessions[task.role_id]
            if not any(spec.name == task.call.name for spec in session.manifest.tools):
                state = "not_enabled"
            else:
                calls += 1
                try:
                    arguments = dict(task.call.arguments)
                    for name, reference in task.references.items():
                        parent = outcomes[reference.task_id].fact
                        if parent is None:
                            raise ReferenceUnavailable("A dependency result is unavailable")
                        arguments[name] = select_reference(parent.facts, reference)
                    if (
                        task.references
                        and len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode())
                        > MAX_ARGUMENT_BYTES
                    ):
                        raise ReferenceUnavailable("Resolved inputs exceed the input budget")
                    result = session.invoke(task.call.model_copy(update={"arguments": arguments}))
                except ReferenceUnavailable:
                    calls -= 1
                    state = "input_unavailable"
                except DomainError as error:
                    state = "access_denied" if error.status == 403 else "unavailable"
                else:
                    size = len(result.model_dump_json().encode())
                    if cancelled is not None and cancelled.is_set():
                        state = "cancelled"
                    elif clock() >= deadline:
                        state = "deadline"
                    elif size > plan.max_fact_bytes - returned_bytes:
                        state = "budget"
                    else:
                        fact = result
                        returned_bytes += size
        outcomes[task.task_id] = ReadTaskResult(
            task_id=task.task_id,
            role_id=task.role_id,
            tool=cast(ToolName, task.call.name),
            state=state,
            fact=fact,
        )
    return ReadPlanResult(
        request_id=actor.request_id,
        tasks=tuple(outcomes[task.task_id] for task in plan.tasks),
        attempted_calls=calls,
        returned_fact_bytes=returned_bytes,
    )
