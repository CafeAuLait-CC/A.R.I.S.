"""Captured read results are evidence of an earlier read, never present authorization."""

import json
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from aris.intelligence.conversation_purpose import ConversationPurpose as ConversationPurpose
from aris.intelligence.conversation_purpose import allows_tool
from aris.intelligence.functional import ROLE_NAMES, TOOL_ROLES, ReadToolCall, RoleId, ToolName
from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.node_report_access import NodeReportScope, captured_node_reports
from aris.intelligence.read_conditions import DependencyMode, dependency_matches
from aris.intelligence.read_plan import ReadPlan, ReadTask, TaskState
from aris.intelligence.read_references import ReadReference, ReferenceName, select_reference
from aris.intelligence.role_dialogue import EXPLANATION_TOOLS, RoleDialogueProgress

MAX_DETAIL_BYTES = 196608
QUERY_WORKFLOW_TOOLS: frozenset[ToolName] = frozenset(
    {
        "vega.hardware.general",
        "lyra.usage.mine",
        "lyra.reports.daily.mine",
        "lyra.reports.weekly.mine",
        "nova.reservations.mine",
        "nova.quota.mine",
        "nova.reminders.mine",
    }
)


class WorkflowReadOrigin(ModelContract):
    plugin_id: str = Field(pattern=r"^plugin\.[a-z][a-z0-9_.-]{0,79}$")
    name: str = Field(min_length=1, max_length=96)
    version: str = Field(min_length=1, max_length=32)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=0, strict=True)


class ModelReadTask(ModelContract):
    plan_id: UUID
    task_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    depends_on: tuple[str, ...] = Field(default=(), max_length=8)
    state: TaskState
    references: dict[ReferenceName, ReadReference] = Field(
        default_factory=dict, max_length=16, exclude_if=lambda value: not value
    )
    workflow: WorkflowReadOrigin | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    run_when: DependencyMode = Field(
        default="all_available", exclude_if=lambda value: value == "all_available"
    )


class ModelReadEvidence(ModelContract):
    id: UUID
    tool: ToolName
    role_id: RoleId
    read_at: AwareDatetime
    facts: dict[str, JsonValue] | None = Field(default=None, repr=False)
    error_code: str | None = Field(default=None, min_length=1, max_length=128)
    task: ModelReadTask | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def bounded_fact(self) -> "ModelReadEvidence":
        if TOOL_ROLES[self.tool] != self.role_id or self.role_id not in ROLE_NAMES:
            raise ValueError("Read evidence role differs from its tool")
        if (self.facts is None) == (self.error_code is None):
            raise ValueError("Read evidence requires either facts or an unavailable outcome")
        if self.task is not None and (self.task.state == "available") != (self.facts is not None):
            raise ValueError("Task status differs from its saved read result")
        if (
            self.task is not None
            and self.task.workflow is not None
            and self.tool not in QUERY_WORKFLOW_TOOLS
        ):
            raise ValueError("Workflow model sources must remain approved queries")
        if (
            self.facts is not None
            and len(json.dumps(self.facts, allow_nan=False, ensure_ascii=False).encode()) > 65536
        ):
            raise ValueError("Captured facts exceed their read budget")
        return self


class ModelParentReference(ModelContract):
    conversation_id: UUID
    through_turn: int = Field(ge=1, le=2000, strict=True)
    depth: int = Field(ge=1, le=8, strict=True)
    history_turns: int = Field(ge=0, le=16000, strict=True)
    model_change_confirmed: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    failed_run_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def recovery_scope(self) -> "ModelParentReference":
        if (self.history_turns == 0 and self.failed_run_id is None) or (
            self.failed_run_id is not None and not self.model_change_confirmed
        ):
            raise ValueError("Only a confirmed failed-question branch can have no history")
        return self


class ModelRunDetails(ModelContract):
    node_report_scopes: tuple[NodeReportScope, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )
    purpose: ConversationPurpose = "resources"
    parent: ModelParentReference | None = None
    evidence: tuple[ModelReadEvidence, ...] = Field(default=(), max_length=8)
    role_dialogue: RoleDialogueProgress | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def bounded_details(self) -> "ModelRunDetails":
        if (
            tuple(sorted(set(self.node_report_scopes))) != self.node_report_scopes
            or not set(captured_node_reports(self.evidence)).issubset(self.node_report_scopes)
            or (
                self.node_report_scopes
                and (self.purpose == "chat" or self.role_dialogue is not None)
            )
        ):
            raise ValueError("Saved node-report context must retain its exact access scopes")
        if self.role_dialogue is not None:
            if self.purpose != "resources" or self.parent is not None:
                raise ValueError("A role explanation requires a new independent resource session")
            claimed: set[UUID] = set()
            for response in self.role_dialogue.responses:
                for identifier in response.evidence_ids:
                    fact = next((item for item in self.evidence if item.id == identifier), None)
                    if fact is None or fact.role_id != response.role:
                        raise ValueError("An explanation source must belong to that exact role")
                    claimed.add(identifier)
            if any(
                item.tool not in EXPLANATION_TOOLS
                or item.task is not None
                or (item.id not in claimed and item.role_id != self.role_dialogue.active_role)
                for item in self.evidence
            ):
                raise ValueError("Role explanations only retain their own approved read facts")
        if self.purpose == "chat" and self.evidence:
            raise ValueError("General conversations cannot contain resource tool evidence")
        if any(not allows_tool(self.purpose, item.tool) for item in self.evidence):
            raise ValueError("Captured evidence differs from this conversation's fixed role")
        if len({item.id for item in self.evidence}) != len(self.evidence):
            raise ValueError("Captured read identifiers must be unique")
        plans: dict[UUID, list[ReadTask]] = {}
        for item in self.evidence:
            if item.task is None:
                continue
            if self.purpose != "resources":
                raise ValueError("Read plans require a resource-assistant conversation")
            plans.setdefault(item.task.plan_id, []).append(
                ReadTask(
                    task_id=item.task.task_id,
                    role_id=item.role_id,
                    call=ReadToolCall(name=item.tool, arguments={}),
                    depends_on=item.task.depends_on,
                    references=item.task.references,
                    run_when=item.task.run_when,
                )
            )
        for tasks in plans.values():
            ReadPlan(tasks=tuple(tasks))
        for plan_id in plans:
            origins = {
                item.task.workflow.model_dump_json() if item.task.workflow is not None else None
                for item in self.evidence
                if item.task is not None and item.task.plan_id == plan_id
            }
            if len(origins) != 1:
                raise ValueError("Read plan steps require one captured workflow origin")
        for item in self.evidence:
            if item.task is None:
                continue
            parents = [
                parent
                for parent in self.evidence
                if parent.task is not None
                and parent.task.plan_id == item.task.plan_id
                and parent.task.task_id in item.task.depends_on
            ]
            matches = dependency_matches(
                item.task.run_when,
                (parent.task.state for parent in parents if parent.task is not None),
            )
            if item.task.state == "available" and not matches:
                raise ValueError(
                    "An available read task must match its declared dependency condition"
                )
            if item.task.state == "available":
                for reference in item.task.references.values():
                    parent = next(
                        (
                            p
                            for p in parents
                            if p.task is not None and p.task.task_id == reference.task_id
                        ),
                        None,
                    )
                    if parent is None or parent.facts is None:
                        raise ValueError("A referenced source must contain facts")
                    select_reference(parent.facts, reference)
            if item.task.state == "dependency" and matches:
                raise ValueError("A dependency-skipped read task cannot match its run condition")
        if len(self.model_dump_json().encode()) > MAX_DETAIL_BYTES:
            raise ValueError("Model result details exceed their byte budget")
        return self
