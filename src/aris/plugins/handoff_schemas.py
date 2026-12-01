"""Short-lived, owner-bound handoffs never grant a workflow command authority."""

from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.modules.reminders.schemas import CreateReminder, ReminderPreview, ReminderView


class WorkflowHandoffSource(AccessContract):
    plugin_id: str = Field(pattern=r"^plugin\.[a-z][a-z0-9_.-]{0,79}$")
    version: str = Field(min_length=1, max_length=32)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=0, strict=True)
    task_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")


class WorkflowReminderGrant(AccessContract):
    purpose: Literal["workflow_reminder_creation_v1"] = "workflow_reminder_creation_v1"
    namespace: IdentityNamespace
    owner_id: UUID
    source: WorkflowHandoffSource
    reminder: CreateReminder = Field(repr=False)
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def bounded(self) -> "WorkflowReminderGrant":
        if (
            not self.issued_at < self.expires_at <= self.issued_at + timedelta(minutes=5)
            or self.reminder.due_at <= self.expires_at
            or self.reminder.repeat is not None
        ):
            raise ValueError("A workflow reminder handoff requires a bounded single reminder")
        return self


class WorkflowReminderProposal(AccessContract):
    command: Literal["plugin.create_reminder"] = "plugin.create_reminder"
    token: str = Field(min_length=32, max_length=16384, repr=False)
    expires_at: AwareDatetime
    preview: ReminderPreview

    @model_validator(mode="after")
    def creation_only(self) -> "WorkflowReminderProposal":
        if self.preview.operation != "create" or not isinstance(
            self.preview.parameters, CreateReminder
        ):
            raise ValueError("A workflow handoff must name one reminder creation")
        return self


class ConfirmWorkflowReminder(AccessContract):
    token: str = Field(min_length=32, max_length=16384, repr=False)


class ConfirmWorkflowReminders(AccessContract):
    tokens: tuple[Annotated[str, Field(min_length=32, max_length=16384)], ...] = Field(
        min_length=2, max_length=4, repr=False
    )

    @model_validator(mode="after")
    def bounded_distinct(self) -> "ConfirmWorkflowReminders":
        if (
            len(set(self.tokens)) != len(self.tokens)
            or sum(len(value.encode()) for value in self.tokens) > 49152
        ):
            raise ValueError("Choose distinct reminder suggestions within the batch budget")
        return self


class WorkflowReminderBatchResult(AccessContract):
    reminders: tuple[ReminderView, ...] = Field(min_length=2, max_length=4)
