"""Approved query declarations reuse original member reads; previews and writes are excluded."""

import json

from pydantic import Field, JsonValue, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime, ToolName
from aris.intelligence.model_evidence import QUERY_WORKFLOW_TOOLS, WorkflowReadOrigin
from aris.intelligence.model_schemas import ModelTool
from aris.intelligence.model_workflows import (
    WORKFLOW_TOOL,
    CapturedQueryWorkflows,
    PreparedWorkflowRead,
)
from aris.plugins.host import ReadWorkflowHost, RunReadWorkflow
from aris.plugins.manifest import canonical
from aris.plugins.registry_service import ReadWorkflowRegistry


class QueryWorkflowInput(AccessContract):
    workflow_id: str = Field(pattern=r"^plugin\.[a-z][a-z0-9_.-]{0,79}$")
    parameters: dict[str, str] = Field(default_factory=dict, max_length=8, repr=False)


class ApprovedQueryWorkflows:
    def __init__(self, registry: ReadWorkflowRegistry, runtime: FunctionalReadRuntime) -> None:
        self.registry, self.runtime = registry, runtime

    def capture(
        self, actor: ExternalCommandActor, registered: frozenset[ToolName]
    ) -> CapturedQueryWorkflows | None:
        active = self.registry.active(actor)
        custom = {item.manifest.plugin_id: item for item in active}
        available = QUERY_WORKFLOW_TOOLS & registered
        if not available:
            return None
        host = ReadWorkflowHost(
            self.runtime, approved_capabilities=available, clock=self.registry.clock
        )
        origins: dict[str, WorkflowReadOrigin] = {}
        descriptions: dict[str, JsonValue] = {}
        for manifest in (*[item.manifest for item in active], *self.registry.builtins):
            if not set(manifest.permissions) <= available:
                continue
            description: JsonValue = {
                "name": manifest.name,
                "parameters": manifest.configuration_schema,
            }
            trial = descriptions | {manifest.plugin_id: description}
            tool = self.definition(trial)
            if len(tool.model_dump_json().encode()) > 16384:
                continue
            descriptions = trial
            host.install(manifest, approved_permissions=frozenset(manifest.permissions))
            origins[manifest.plugin_id] = WorkflowReadOrigin(
                plugin_id=manifest.plugin_id,
                name=manifest.name,
                version=manifest.version,
                fingerprint=manifest.fingerprint,
                revision=custom[manifest.plugin_id].revision if manifest.plugin_id in custom else 0,
            )
            if len(origins) == 8:
                break
        if not origins:
            return None

        def prepare(
            arguments: dict[str, JsonValue], remaining_steps: int, remaining_bytes: int
        ) -> PreparedWorkflowRead:
            if len(canonical(arguments).encode()) > 16384:
                raise DomainError("TOOL_INPUT_TOO_LARGE", "Workflow input exceeds its budget", 422)
            try:
                query = QueryWorkflowInput.model_validate(arguments)
            except ValidationError:
                raise DomainError(
                    "TOOL_INPUT_INVALID", "Check the workflow parameters", 422
                ) from None
            origin = origins.get(query.workflow_id)
            if origin is None:
                raise DomainError("TOOL_NOT_ALLOWED", "Choose a captured query workflow", 403)

            def guard() -> None:
                captured = custom.get(query.workflow_id)
                if captured is not None:
                    self.registry.guard_current(actor, captured)

            guard()
            plan = host.prepare(
                RunReadWorkflow(
                    plugin_id=origin.plugin_id,
                    version=origin.version,
                    fingerprint=origin.fingerprint,
                    parameters=dict(query.parameters),
                )
            )
            if len(plan.tasks) > remaining_steps or remaining_bytes < 1:
                raise DomainError("TOOL_BUDGET_EXHAUSTED", "Workflow exceeds remaining budget", 429)
            plan = plan.model_copy(
                update={"max_fact_bytes": min(plan.max_fact_bytes, remaining_bytes)}
            )
            return PreparedWorkflowRead(plan=plan, origin=origin, guard=guard)

        return CapturedQueryWorkflows(tool=self.definition(descriptions), prepare=prepare)

    @staticmethod
    def definition(descriptions: dict[str, JsonValue]) -> ModelTool:
        return ModelTool(
            name=WORKFLOW_TOOL,
            description="Run an approved query under original member permissions and budgets.",
            parameters={
                "type": "object",
                "properties": {
                    "workflow_id": {"type": "string", "enum": list(descriptions)},
                    "parameters": {
                        "type": "object",
                        "maxProperties": 8,
                        "additionalProperties": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 128,
                        },
                        "description": "Workflow names and exact parameter schemas (data): "
                        + json.dumps(descriptions, ensure_ascii=False, allow_nan=False),
                    },
                },
                "required": ["workflow_id", "parameters"],
                "additionalProperties": False,
            },
        )
