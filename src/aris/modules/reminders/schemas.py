import hashlib
import json
from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.schemas import AccessContract, AccessScope

PERMISSION = "reminder.manage_own"
KIND = "reminder.personal.once"
WAKE_CHANNEL = "aris_personal_reminders"
GLOBAL = AccessScope(type="global", id="*")


class ReminderContent(AccessContract):
    due_at: AwareDatetime
    text: str = Field(min_length=1, max_length=1000, repr=False)

    @field_validator("due_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @field_validator("text")
    @classmethod
    def readable(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(c) < 32 and c not in "\n\t" for c in value):
            raise ValueError("Enter readable reminder text")
        return value


class CreateReminder(ReminderContent):
    id: UUID


class PreviewReminderCreation(ReminderContent):
    id: UUID | None = None


class PreviewReminderCancellation(AccessContract):
    id: UUID


class CancelReminder(AccessContract):
    id: UUID
    expected_version: int = Field(ge=1, strict=True)


class ReminderQuery(AccessContract):
    state: Literal["upcoming", "history"] = "upcoming"
    after: UUID | None = None
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class ReminderView(AccessContract):
    id: UUID
    due_at: AwareDatetime
    text: str = Field(repr=False)
    state: Literal["scheduled", "cancelled", "dispatching", "expired"]
    version: int
    created_at: AwareDatetime
    updated_at: AwareDatetime
    delivery: Literal["queued", "running", "delivered", "failed", "uncertain"] | None = None


class ReminderPage(AccessContract):
    reminders: tuple[ReminderView, ...]
    next_cursor: UUID | None
    read_at: AwareDatetime


class ReminderPreview(AccessContract):
    operation: Literal["create", "cancel"]
    command: Literal["reminder.create_own", "reminder.cancel_own"]
    parameters: CreateReminder | CancelReminder = Field(repr=False)
    reminder: ReminderView | None = None
    generated_at: AwareDatetime
    write_executed: Literal[False] = False

    @model_validator(mode="after")
    def matching_operation(self) -> "ReminderPreview":
        if self.operation == "create":
            valid = (
                self.command == "reminder.create_own"
                and isinstance(self.parameters, CreateReminder)
                and self.reminder is None
            )
        else:
            valid = (
                self.command == "reminder.cancel_own"
                and isinstance(self.parameters, CancelReminder)
                and self.reminder is not None
                and self.reminder.state == "scheduled"
                and self.parameters.id == self.reminder.id
                and self.parameters.expected_version == self.reminder.version
            )
        if not valid:
            raise ValueError("Reminder preview differs from its operation")
        return self


def fingerprint(request: CreateReminder, owner: UUID, namespace: str) -> str:
    value = [str(owner), namespace, request.model_dump(mode="json")]
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def event_id(id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, "aris.personal.reminder/" + str(id))
