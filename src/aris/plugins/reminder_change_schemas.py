"""Purpose-bound preview parameters never authorize a workflow to change reminders itself."""

from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.modules.reminders.schemas import CancelReminder, ReminderPreview, ReplaceReminder
from aris.plugins.handoff_schemas import WorkflowHandoffSource

ReminderChangeOperation = Literal["cancel", "replace"]


class WorkflowReminderChangeGrant(AccessContract):
    purpose: Literal["workflow_reminder_change_v1"] = "workflow_reminder_change_v1"
    namespace: IdentityNamespace
    owner_id: UUID
    source: WorkflowHandoffSource
    operation: ReminderChangeOperation
    parameters: CancelReminder | ReplaceReminder = Field(repr=False)
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def bounded(self) -> "WorkflowReminderChangeGrant":
        if (
            not self.issued_at < self.expires_at <= self.issued_at + timedelta(minutes=5)
            or (self.operation == "cancel") != isinstance(self.parameters, CancelReminder)
            or (
                isinstance(self.parameters, ReplaceReminder)
                and self.parameters.replacement.due_at <= self.expires_at
            )
        ):
            raise ValueError("Reminder changes require a bounded matching operation")
        return self


class WorkflowReminderChangeProposal(AccessContract):
    command: Literal["plugin.cancel_reminder", "plugin.replace_reminder"]
    task_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    token: str = Field(min_length=32, max_length=16384, repr=False)
    expires_at: AwareDatetime
    preview: ReminderPreview

    @model_validator(mode="after")
    def matching_operation(self) -> "WorkflowReminderChangeProposal":
        if (
            self.preview.operation not in {"cancel", "replace"}
            or self.command != "plugin." + self.preview.operation + "_reminder"
        ):
            raise ValueError("Reminder change handoff differs from its fixed command")
        return self
