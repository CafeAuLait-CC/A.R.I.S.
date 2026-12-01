"""Pure declaration checks; no registration, role grant or tool execution."""

from typing import Literal

from pydantic import Field, ValidationError, model_validator

from aris.core.access.schemas import AccessContract
from aris.plugins.builtins import WORKFLOW_CAPABILITIES
from aris.plugins.manifest import ReadWorkflowManifest, parse_manifest

MAX_MANIFEST_BYTES = 16384


def workflow_schema() -> dict[str, object]:
    schema = ReadWorkflowManifest.model_json_schema()
    capabilities = sorted(WORKFLOW_CAPABILITIES)
    schema["properties"]["permissions"]["items"]["enum"] = capabilities
    schema["$defs"]["WorkflowStep"]["properties"]["capability"]["enum"] = capabilities
    schema["x-aris-manifest-max-bytes"] = MAX_MANIFEST_BYTES
    return schema


class CheckReadWorkflow(AccessContract):
    manifest_json: str = Field(min_length=1, max_length=MAX_MANIFEST_BYTES, repr=False)


class WorkflowIssue(AccessContract):
    field: str = Field(max_length=128)
    message: str = Field(min_length=1, max_length=240)


class CheckedWorkflow(AccessContract):
    plugin_id: str
    name: str
    version: str
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    permissions: tuple[str, ...] = Field(max_length=8)
    parameters: int = Field(ge=0, le=8)
    steps: int = Field(ge=1, le=8)
    max_calls: int = Field(ge=1, le=8)
    timeout_seconds: float = Field(gt=0, le=8)
    produces_proposals: bool


class WorkflowCheckResult(AccessContract):
    kind: Literal["declaration_check"] = "declaration_check"
    valid: bool
    issues: tuple[WorkflowIssue, ...] = Field(default=(), max_length=8)
    summary: CheckedWorkflow | None = None

    @model_validator(mode="after")
    def consistent(self) -> "WorkflowCheckResult":
        if (self.valid and (self.summary is None or self.issues)) or (
            not self.valid and (self.summary is not None or not self.issues)
        ):
            raise ValueError("Workflow check state differs")
        return self


def check_workflow(body: bytes) -> WorkflowCheckResult:
    def invalid(field: str, message: str) -> WorkflowCheckResult:
        return WorkflowCheckResult(
            valid=False, issues=(WorkflowIssue(field=field, message=message),)
        )

    if len(body) > MAX_MANIFEST_BYTES:
        return invalid("manifest_json", "The declaration must fit within 16 KiB.")
    try:
        manifest = parse_manifest(body)
    except ValidationError as error:
        return WorkflowCheckResult(
            valid=False,
            issues=tuple(
                WorkflowIssue(
                    field=".".join(map(str, part["loc"]))[:128] or "manifest_json",
                    message=part["msg"][:240],
                )
                for part in error.errors(include_input=False, include_url=False)[:8]
            ),
        )
    except (ValueError, TypeError, RecursionError):
        return invalid("manifest_json", "Check JSON syntax, encoding and duplicate fields.")
    if set(manifest.permissions) - WORKFLOW_CAPABILITIES:
        return invalid("permissions", "This host does not support all declared capabilities.")
    return WorkflowCheckResult(
        valid=True,
        summary=CheckedWorkflow(
            plugin_id=manifest.plugin_id,
            name=manifest.name,
            version=manifest.version,
            fingerprint=manifest.fingerprint,
            permissions=manifest.permissions,
            parameters=len(manifest.parameters),
            steps=len(manifest.steps),
            max_calls=manifest.max_calls,
            timeout_seconds=manifest.timeout_seconds,
            produces_proposals=any(value.endswith("_preview") for value in manifest.permissions),
        ),
    )
