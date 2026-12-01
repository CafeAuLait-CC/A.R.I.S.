"""Strict declarative read manifests expose no Python, database or transport handles."""

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue, model_validator

from aris.core.access.schemas import AccessContract

RESERVED = frozenset(
    {
        "owner_id",
        "user_id",
        "actor",
        "actor_id",
        "subject",
        "principal",
        "credential",
        "token",
        "authorization",
        "database_url",
        "slack_token",
    }
)


def canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


class WorkflowParameter(AccessContract):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    title: str = Field(min_length=1, max_length=96)
    max_length: int = Field(default=128, ge=1, le=128, strict=True)
    choices: tuple[str, ...] = Field(default=(), max_length=16)
    default: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def bounded_values(self) -> "WorkflowParameter":
        if self.name in RESERVED or len(set(self.choices)) != len(self.choices):
            raise ValueError("Workflow parameters cannot supply identity or credentials")
        if any(not value or len(value) > self.max_length for value in self.choices):
            raise ValueError("Workflow choices exceed the parameter budget")
        if self.default is not None and (
            not self.default
            or len(self.default) > self.max_length
            or (self.choices and self.default not in self.choices)
        ):
            raise ValueError("Workflow default differs from its parameter")
        return self


class ConstantArgument(AccessContract):
    source: Literal["constant"]
    value: JsonValue = Field(repr=False)


class ParameterArgument(AccessContract):
    source: Literal["parameter"]
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")


class AfterMinutesArgument(AccessContract):
    source: Literal["after_minutes"]
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")


Argument = Annotated[
    ConstantArgument | ParameterArgument | AfterMinutesArgument, Field(discriminator="source")
]


class WorkflowStep(AccessContract):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    capability: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,95}$")
    arguments: dict[str, Argument] = Field(default_factory=dict, max_length=16, repr=False)
    depends_on: tuple[str, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def no_identity_override(self) -> "WorkflowStep":
        if any(key in RESERVED for key in self.arguments):
            raise ValueError("Workflow arguments cannot override the gateway identity")
        if any(
            isinstance(value, AfterMinutesArgument)
            and (self.capability != "nova.reminders.create_preview" or key != "due_at")
            for key, value in self.arguments.items()
        ):
            raise ValueError("Relative time is only available for a reminder creation preview")
        return self


class ReadWorkflowManifest(AccessContract):
    plugin_id: str = Field(pattern=r"^plugin\.[a-z][a-z0-9_.-]{0,79}$")
    name: str = Field(min_length=1, max_length=96)
    description: str = Field(min_length=1, max_length=1024)
    version: str = Field(pattern=r"^(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$")
    compatible_sdk: Literal[1] = 1
    entry: Literal["declarative_read_v1"] = "declarative_read_v1"
    permissions: tuple[str, ...] = Field(min_length=1, max_length=8)
    provided_tools: tuple[str, ...] = Field(min_length=1, max_length=1)
    parameters: tuple[WorkflowParameter, ...] = Field(default=(), max_length=8)
    steps: tuple[WorkflowStep, ...] = Field(min_length=1, max_length=8)
    max_calls: int = Field(default=8, ge=1, le=8, strict=True)
    max_fact_bytes: int = Field(default=131072, ge=1, le=131072, strict=True)
    timeout_seconds: int = Field(default=8, ge=1, le=8, strict=True)
    subscriptions: tuple[str, ...] = Field(default=(), max_length=0)
    migrations: tuple[str, ...] = Field(default=(), max_length=0)
    uninstall: Literal["unregister_stateless"] = "unregister_stateless"

    @model_validator(mode="after")
    def coherent(self) -> "ReadWorkflowManifest":
        names = {p.name for p in self.parameters}
        ids = {step.id for step in self.steps}
        if (
            len(names) != len(self.parameters)
            or len(ids) != len(self.steps)
            or len(set(self.permissions)) != len(self.permissions)
        ):
            raise ValueError("Workflow declarations require distinct identities")
        if self.provided_tools != (self.plugin_id + ".run",) or set(self.permissions) != {
            step.capability for step in self.steps
        }:
            raise ValueError("Workflow entry and permissions must match its declared steps")
        if any(
            isinstance(value, ParameterArgument | AfterMinutesArgument) and value.name not in names
            for step in self.steps
            for value in step.arguments.values()
        ):
            raise ValueError("Workflow step references an undeclared parameter")
        if any(
            set(step.depends_on) - ids or len(set(step.depends_on)) != len(step.depends_on)
            for step in self.steps
        ):
            raise ValueError("Workflow dependencies differ")
        done: set[str] = set()
        while len(done) < len(ids):
            ready = {
                step.id
                for step in self.steps
                if step.id not in done and set(step.depends_on) <= done
            }
            if not ready:
                raise ValueError("Workflow dependencies contain a cycle")
            done.update(ready)
        if len(canonical(self.model_dump(mode="json")).encode()) > 65536:
            raise ValueError("Workflow manifest exceeds its byte budget")
        return self

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(canonical(self.model_dump(mode="json")).encode()).hexdigest()

    @property
    def configuration_schema(self) -> dict[str, JsonValue]:
        properties: dict[str, JsonValue] = {}
        for item in self.parameters:
            value: dict[str, JsonValue] = {
                "type": "string",
                "title": item.title,
                "minLength": 1,
                "maxLength": item.max_length,
            }
            if item.choices:
                value["enum"] = list(item.choices)
            if item.default is not None:
                value["default"] = item.default
            properties[item.name] = value
        return {
            "type": "object",
            "properties": properties,
            "required": [item.name for item in self.parameters if item.default is None],
            "additionalProperties": False,
        }


def parse_manifest(body: bytes) -> ReadWorkflowManifest:
    if len(body) > 65536:
        raise ValueError("Workflow manifest exceeds its byte budget")

    def object_pairs(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        value: dict[str, JsonValue] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate workflow field")
            value[key] = item
        return value

    return ReadWorkflowManifest.model_validate(json.loads(body, object_pairs_hook=object_pairs))
