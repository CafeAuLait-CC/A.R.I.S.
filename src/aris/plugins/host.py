"""Explicitly approved read workflows borrow only authenticated role capabilities."""

from collections.abc import Callable
from datetime import UTC, datetime
from threading import Event, RLock
from time import monotonic
from typing import Literal, cast

from pydantic import Field, JsonValue

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import TOOL_ROLES, FunctionalReadRuntime, ReadToolCall, ToolName
from aris.intelligence.read_plan import ReadPlan, ReadTask, ReadTaskResult, execute_read_plan
from aris.intelligence.read_references import ReadReference
from aris.plugins.argument_resolution import resolve_argument
from aris.plugins.booking_handoff_schemas import WorkflowBookingProposal
from aris.plugins.handoff_schemas import WorkflowReminderProposal
from aris.plugins.manifest import (
    ReadWorkflowManifest,
    TaskResultArgument,
    canonical,
    is_iso_calendar_date,
)
from aris.plugins.reminder_change_schemas import WorkflowReminderChangeProposal


class WorkflowDescription(AccessContract):
    manifest: ReadWorkflowManifest
    fingerprint: str
    configuration_schema: dict[str, JsonValue]


class WorkflowCatalog(AccessContract):
    workflows: tuple[WorkflowDescription, ...] = Field(max_length=64)


class RunReadWorkflow(AccessContract):
    plugin_id: str = Field(pattern=r"^plugin\.[a-z][a-z0-9_.-]{0,79}$")
    version: str = Field(min_length=1, max_length=32)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    parameters: dict[str, JsonValue] = Field(default_factory=dict, max_length=8, repr=False)


class ReadWorkflowResult(AccessContract):
    plugin_id: str
    version: str
    fingerprint: str
    request_id: str
    read_at: datetime
    state: Literal["completed", "partial", "unavailable"]
    tasks: tuple[ReadTaskResult, ...] = Field(max_length=8)
    attempted_calls: int = Field(ge=0, le=8)
    returned_fact_bytes: int = Field(ge=0, le=131072)
    proposals: tuple[WorkflowReminderProposal, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )
    reservation_proposals: tuple[WorkflowBookingProposal, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )
    reminder_change_proposals: tuple[WorkflowReminderChangeProposal, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )


class ReadWorkflowHost:
    def __init__(
        self,
        runtime: FunctionalReadRuntime,
        *,
        approved_capabilities: frozenset[ToolName],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not approved_capabilities or approved_capabilities - set(TOOL_ROLES):
            raise ValueError("Workflow host requires known read-only capabilities")
        self.runtime, self.approved = runtime, approved_capabilities
        self.clock = clock or (lambda: datetime.now(UTC))
        self._entries: dict[str, ReadWorkflowManifest] = {}
        self._lock = RLock()

    def install(
        self,
        manifest: ReadWorkflowManifest,
        *,
        approved_permissions: frozenset[str],
        replaces: str | None = None,
    ) -> WorkflowDescription:
        manifest = ReadWorkflowManifest.model_validate(manifest.model_dump(mode="json"))
        if (
            set(manifest.permissions) != approved_permissions
            or approved_permissions - self.approved
        ):
            raise DomainError(
                "PLUGIN_PERMISSION_NOT_APPROVED",
                "Workflow permissions require explicit host approval",
                403,
            )
        with self._lock:
            previous = self._entries.get(manifest.plugin_id)
            if (previous is None and replaces is not None) or (
                previous is not None and previous.fingerprint != replaces
            ):
                raise DomainError("PLUGIN_CHANGED", "Workflow registration changed", 409)
            if previous is None and len(self._entries) >= 32:
                raise DomainError("PLUGIN_LIMIT", "Workflow registry is full", 409)
            self._entries[manifest.plugin_id] = manifest
        return self.describe(manifest)

    def uninstall(self, plugin_id: str, expected_fingerprint: str) -> None:
        with self._lock:
            manifest = self._entries.get(plugin_id)
            if manifest is None:
                raise DomainError("NOT_FOUND", "Workflow was not found", 404)
            if manifest.fingerprint != expected_fingerprint:
                raise DomainError("PLUGIN_CHANGED", "Workflow registration changed", 409)
            del self._entries[plugin_id]

    @staticmethod
    def describe(manifest: ReadWorkflowManifest) -> WorkflowDescription:
        return WorkflowDescription(
            manifest=manifest.model_copy(deep=True),
            fingerprint=manifest.fingerprint,
            configuration_schema=manifest.configuration_schema,
        )

    def catalog(self) -> WorkflowCatalog:
        with self._lock:
            return WorkflowCatalog(
                workflows=tuple(self.describe(item) for _, item in sorted(self._entries.items()))
            )

    def _current(self, request: RunReadWorkflow) -> ReadWorkflowManifest:
        with self._lock:
            manifest = self._entries.get(request.plugin_id)
            if manifest is None:
                raise DomainError("NOT_FOUND", "Workflow was not found", 404)
            if manifest.version != request.version or manifest.fingerprint != request.fingerprint:
                raise DomainError(
                    "PLUGIN_CHANGED", "Workflow changed; reload its current definition", 409
                )
            return manifest

    def prepare(self, request: RunReadWorkflow) -> ReadPlan:
        """Validate declaration inputs and prepare data; no role tool is invoked."""
        request = RunReadWorkflow.model_validate(request.model_dump(mode="json"))
        manifest = self._current(request)
        if len(canonical(request.parameters).encode()) > 16384 or set(request.parameters) - {
            item.name for item in manifest.parameters
        }:
            raise DomainError(
                "PLUGIN_INPUT_INVALID", "Workflow parameters differ from its schema", 422
            )
        values: dict[str, str] = {}
        for item in manifest.parameters:
            value = request.parameters.get(item.name, item.default)
            if (
                not isinstance(value, str)
                or not value
                or len(value) > item.max_length
                or (item.choices and value not in item.choices)
            ):
                raise DomainError("PLUGIN_INPUT_INVALID", "Check the workflow parameters", 422)
            if item.input_type == "date" and not is_iso_calendar_date(value):
                raise DomainError(
                    "PLUGIN_INPUT_INVALID", "Enter a calendar date as YYYY-MM-DD", 422
                )
            values[item.name] = value
        prepared_at = self.clock()

        display = {
            p.name: p.choice_labels.get(
                values[p.name],
                values[p.name].replace("T", " ")
                if p.input_type == "datetime-local"
                else values[p.name],
            )
            for p in manifest.parameters
        }

        return ReadPlan(
            tasks=tuple(
                ReadTask(
                    task_id=step.id,
                    role_id=TOOL_ROLES[cast(ToolName, step.capability)],
                    call=ReadToolCall(
                        name=step.capability,
                        arguments={
                            key: resolve_argument(
                                value,
                                values,
                                display,
                                prepared_at,
                                reminder_time=step.capability == "nova.reminders.create_preview",
                            )
                            for key, value in step.arguments.items()
                            if not isinstance(value, TaskResultArgument)
                        },
                    ),
                    depends_on=step.depends_on,
                    run_when=step.run_when,
                    references={
                        key: ReadReference(task_id=value.task_id, path=value.path)
                        for key, value in step.arguments.items()
                        if isinstance(value, TaskResultArgument)
                    },
                )
                for step in manifest.steps
            ),
            max_calls=manifest.max_calls,
            max_fact_bytes=manifest.max_fact_bytes,
            timeout_seconds=manifest.timeout_seconds,
        )

    def execute(
        self,
        actor: ExternalCommandActor,
        request: RunReadWorkflow,
        *,
        cancelled: Event | None = None,
        deadline_clock: Callable[[], float] = monotonic,
        current_guard: Callable[[], None] | None = None,
    ) -> ReadWorkflowResult:
        request = RunReadWorkflow.model_validate(request.model_dump(mode="json"))
        actor = ExternalCommandActor.model_validate(actor.model_dump(mode="json"))
        manifest = self._current(request)

        def current() -> None:
            self._current(request)
            if current_guard is not None:
                current_guard()

        current()
        plan = self.prepare(request)
        try:
            result = execute_read_plan(
                self.runtime,
                actor,
                plan,
                clock=deadline_clock,
                cancelled=cancelled,
                before_task=current,
            )
        except DomainError:
            raise
        except Exception:
            raise DomainError(
                "PLUGIN_UNAVAILABLE", "This workflow is temporarily unavailable", 503
            ) from None
        current()
        complete = all(item.state == "available" for item in result.tasks)
        partial = any(item.state == "available" for item in result.tasks)
        return ReadWorkflowResult(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            fingerprint=manifest.fingerprint,
            request_id=actor.request_id,
            read_at=self.clock(),
            state="completed" if complete else "partial" if partial else "unavailable",
            tasks=result.tasks,
            attempted_calls=result.attempted_calls,
            returned_fact_bytes=result.returned_fact_bytes,
        )
