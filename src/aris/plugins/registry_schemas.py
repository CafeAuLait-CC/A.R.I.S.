"""Reviewed data manifests and version-bound, administrator-only lifecycle requests."""

from typing import Literal

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.schemas import AccessContract
from aris.plugins.manifest import ReadWorkflowManifest, parse_manifest

WorkflowState = Literal["enabled", "disabled", "removed"]
PLUGIN_PATTERN = r"^plugin\.[a-z][a-z0-9_.-]{0,79}$"


class SaveReadWorkflow(AccessContract):
    manifest_json: str = Field(min_length=1, max_length=16384, repr=False)
    expected_revision: int = Field(ge=0, strict=True)
    approved_permissions: tuple[str, ...] = Field(min_length=1, max_length=8)
    enabled: bool = Field(strict=True)

    @field_validator("manifest_json")
    @classmethod
    def valid_manifest(cls, value: str) -> str:
        if len(value.encode()) > 16384:
            raise ValueError("Registry manifests must fit within sixteen KiB")
        parse_manifest(value.encode())
        return value

    @model_validator(mode="after")
    def exact_approval(self) -> "SaveReadWorkflow":
        if len(set(self.approved_permissions)) != len(self.approved_permissions) or set(
            self.approved_permissions
        ) != set(self.manifest.permissions):
            raise ValueError("Approve exactly the capabilities declared by the manifest")
        return self

    @property
    def manifest(self) -> ReadWorkflowManifest:
        return parse_manifest(self.manifest_json.encode())


class ChangeReadWorkflowState(AccessContract):
    plugin_id: str = Field(pattern=PLUGIN_PATTERN)
    expected_revision: int = Field(ge=1, strict=True)
    state: WorkflowState


class RestoreReadWorkflow(AccessContract):
    plugin_id: str = Field(pattern=PLUGIN_PATTERN)
    expected_revision: int = Field(ge=1, strict=True)
    source_revision: int = Field(ge=1, strict=True)
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: str = Field(pattern=r"^(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$")
    approved_permissions: tuple[str, ...] = Field(min_length=1, max_length=8)
    enabled: bool = Field(strict=True)

    @model_validator(mode="after")
    def bounded_source(self) -> "RestoreReadWorkflow":
        if self.source_revision > self.expected_revision or len(
            set(self.approved_permissions)
        ) != len(self.approved_permissions):
            raise ValueError("Choose an existing revision and distinct approved capabilities")
        return self


class RegisteredReadWorkflow(AccessContract):
    manifest: ReadWorkflowManifest
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=1, strict=True)
    state: WorkflowState
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def exact_content(self) -> "RegisteredReadWorkflow":
        if self.fingerprint != self.manifest.fingerprint or self.updated_at < self.created_at:
            raise ValueError("Registered workflow content differs")
        return self


class ReadWorkflowManagement(AccessContract):
    workflows: tuple[RegisteredReadWorkflow, ...] = Field(max_length=64)
    approved_capabilities: tuple[str, ...] = Field(max_length=12)
    builtins: tuple[ReadWorkflowManifest, ...] = Field(max_length=13)
    read_at: AwareDatetime


class WorkflowHistoryQuery(AccessContract):
    plugin_id: str = Field(pattern=PLUGIN_PATTERN)
    before_revision: int | None = Field(default=None, ge=1, strict=True)
    limit: int = Field(default=20, ge=1, le=20, strict=True)


class WorkflowHistoryEntry(AccessContract):
    workflow: RegisteredReadWorkflow
    actor_id: str
    action: Literal["saved", "state_changed"]


class ReadWorkflowHistory(AccessContract):
    entries: tuple[WorkflowHistoryEntry, ...] = Field(max_length=20)
    next_before_revision: int | None
