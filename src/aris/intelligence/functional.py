"""Bounded read-tool sessions for a previously authenticated gateway subject."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError

RoleId = Literal["aris_orchestrator", "vega", "lyra", "nova"]
ToolName = Literal[
    "vega.hardware.general",
    "lyra.usage.mine",
    "lyra.reports.daily.mine",
    "lyra.reports.monthly.mine",
    "lyra.reports.weekly.mine",
    "lyra.reports.weekly.node",
    "lyra.reports.daily.node",
    "lyra.reports.weekly.combined.node",
    "lyra.reports.weekly.combined.mine",
    "nova.reservations.mine",
    "nova.reservations.change_preview",
    "nova.reservations.choices",
    "nova.reservations.availability",
    "nova.reservations.create_preview",
    "nova.reservations.extend_preview",
    "nova.quota.mine",
    "nova.reminders.mine",
    "nova.reminders.create_preview",
    "nova.reminders.cancel_preview",
    "nova.reminders.replace_preview",
]
ROLE_NAMES: dict[RoleId, str] = {
    "aris_orchestrator": "Aris",
    "vega": "Vega",
    "lyra": "Lyra",
    "nova": "Nova",
}
TOOL_ROLES: dict[ToolName, RoleId] = {
    "vega.hardware.general": "vega",
    "lyra.usage.mine": "lyra",
    "lyra.reports.daily.mine": "lyra",
    "lyra.reports.monthly.mine": "lyra",
    "lyra.reports.weekly.mine": "lyra",
    "lyra.reports.weekly.node": "lyra",
    "lyra.reports.daily.node": "lyra",
    "lyra.reports.weekly.combined.node": "lyra",
    "lyra.reports.weekly.combined.mine": "lyra",
    "nova.reservations.mine": "nova",
    "nova.reservations.change_preview": "nova",
    "nova.reservations.choices": "nova",
    "nova.reservations.availability": "nova",
    "nova.reservations.create_preview": "nova",
    "nova.reservations.extend_preview": "nova",
    "nova.quota.mine": "nova",
    "nova.reminders.mine": "nova",
    "nova.reminders.create_preview": "nova",
    "nova.reminders.cancel_preview": "nova",
    "nova.reminders.replace_preview": "nova",
}
MAX_ARGUMENT_BYTES = 16384
MAX_FACT_BYTES = 65536
MAX_TOOL_CALLS = 8


class ReadToolDefinition(AccessContract):
    name: ToolName
    schema_version: Literal[1] = 1
    effect: Literal["read"] = "read"
    input_schema: dict[str, JsonValue]
    output_schema: dict[str, JsonValue]


class RoleManifest(AccessContract):
    role_id: RoleId
    display_name: str
    tools: tuple[ReadToolDefinition, ...]


class ReadToolCall(AccessContract):
    name: str = Field(min_length=1, max_length=96, pattern=r"^[a-z][a-z0-9_.-]+$")
    schema_version: int = Field(default=1, ge=1, strict=True)
    arguments: dict[str, JsonValue] = Field(default_factory=dict, max_length=16, repr=False)


class ReadToolFact(AccessContract):
    role_id: RoleId
    tool: ToolName
    schema_version: Literal[1] = 1
    request_id: str
    facts: dict[str, JsonValue] = Field(repr=False)


@dataclass(frozen=True)
class ReadTool:
    definition: ReadToolDefinition
    read: Callable[[ExternalCommandActor, dict[str, JsonValue]], dict[str, JsonValue]]
    validate_input: Callable[[dict[str, JsonValue]], None] | None = None


def bind_read_tool[Input: BaseModel, Output: BaseModel](
    name: ToolName,
    input_model: type[Input],
    output_model: type[Output],
    read: Callable[[ExternalCommandActor, Input], Output],
) -> ReadTool:
    def parse(arguments: dict[str, JsonValue]) -> Input:
        try:
            return input_model.model_validate(arguments)
        except ValidationError:
            raise DomainError("TOOL_INPUT_INVALID", "Tool arguments are invalid", 422) from None

    def validate(arguments: dict[str, JsonValue]) -> None:
        parse(arguments)

    def invoke(
        actor: ExternalCommandActor, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        parsed = parse(arguments)
        result = read(actor, parsed)
        try:
            return output_model.model_validate(result.model_dump(mode="json")).model_dump(
                mode="json"
            )
        except ValidationError:
            raise DomainError("TOOL_OUTPUT_INVALID", "Tool output is invalid", 503) from None

    return ReadTool(
        ReadToolDefinition(
            name=name,
            input_schema=input_model.model_json_schema(),
            output_schema=output_model.model_json_schema(),
        ),
        invoke,
        validate,
    )


class FunctionalReadRuntime:
    def __init__(self, tools: tuple[ReadTool, ...]) -> None:
        self._tools = {tool.definition.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("Read tools must have unique names")

    def validate_call(self, role_id: RoleId, call: ReadToolCall) -> None:
        """Check the original bound input model, without resolving an actor or reading facts."""
        call = ReadToolCall.model_validate(call.model_dump(mode="json"))
        tool = self._tools.get(cast(ToolName, call.name))
        if (
            tool is None
            or TOOL_ROLES.get(cast(ToolName, call.name)) != role_id
            or tool.validate_input is None
        ):
            raise DomainError("TOOL_NOT_ALLOWED", "This query cannot be prepared", 403)
        if call.schema_version != tool.definition.schema_version:
            raise DomainError("TOOL_SCHEMA_UNSUPPORTED", "Tool schema version is unsupported", 422)
        if (
            len(json.dumps(call.arguments, allow_nan=False, ensure_ascii=False).encode())
            > MAX_ARGUMENT_BYTES
        ):
            raise DomainError("TOOL_INPUT_TOO_LARGE", "Tool arguments exceed the byte budget", 422)
        tool.validate_input(call.arguments)

    def manifest(self, role_id: RoleId) -> RoleManifest:
        return RoleManifest(
            role_id=role_id,
            display_name=ROLE_NAMES[role_id],
            tools=tuple(
                tool.definition.model_copy(deep=True)
                for name, tool in self._tools.items()
                if TOOL_ROLES[name] == role_id
            ),
        )

    def open_session(
        self, role_id: RoleId, actor: ExternalCommandActor, *, max_calls: int = 4
    ) -> "FunctionalReadSession":
        return FunctionalReadSession(
            self.manifest(role_id),
            actor,
            {name: tool for name, tool in self._tools.items() if TOOL_ROLES[name] == role_id},
            max_calls,
        )


class FunctionalReadSession:
    def __init__(
        self,
        manifest: RoleManifest,
        actor: ExternalCommandActor,
        tools: dict[ToolName, ReadTool],
        max_calls: int,
    ) -> None:
        if type(max_calls) is not int or not 1 <= max_calls <= MAX_TOOL_CALLS:
            raise ValueError("Functional sessions require a bounded tool-call count")
        self.manifest = manifest
        self._actor = ExternalCommandActor.model_validate(actor.model_dump(mode="json"))
        self._tools: dict[str, ReadTool] = {name: tool for name, tool in tools.items()}
        self._remaining = max_calls
        self._lock = Lock()

    def invoke(self, call: ReadToolCall) -> ReadToolFact:
        call = ReadToolCall.model_validate(call.model_dump(mode="json"))
        tool = self._tools.get(call.name)
        if tool is None:
            raise DomainError("TOOL_NOT_ALLOWED", "Tool is not available to this role", 403)
        if call.schema_version != tool.definition.schema_version:
            raise DomainError("TOOL_SCHEMA_UNSUPPORTED", "Tool schema version is unsupported", 422)
        try:
            size = len(json.dumps(call.arguments, allow_nan=False, ensure_ascii=False).encode())
        except (ValueError, RecursionError):
            raise DomainError("TOOL_INPUT_INVALID", "Tool arguments are invalid", 422) from None
        if size > MAX_ARGUMENT_BYTES:
            raise DomainError("TOOL_INPUT_TOO_LARGE", "Tool arguments exceed the byte budget", 422)
        with self._lock:
            if not self._remaining:
                raise DomainError("TOOL_BUDGET_EXHAUSTED", "Role session has no calls left", 429)
            self._remaining -= 1
        facts = tool.read(self._actor, call.arguments)
        try:
            size = len(json.dumps(facts, allow_nan=False, ensure_ascii=False).encode())
        except (ValueError, RecursionError):
            raise DomainError("TOOL_OUTPUT_INVALID", "Tool output is invalid", 503) from None
        if size > MAX_FACT_BYTES:
            raise DomainError("TOOL_OUTPUT_TOO_LARGE", "Tool result exceeds the byte budget", 503)
        return ReadToolFact(
            role_id=self.manifest.role_id,
            tool=tool.definition.name,
            request_id=self._actor.request_id,
            facts=facts,
        )
