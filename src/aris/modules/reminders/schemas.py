import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.schemas import AccessContract, AccessScope
from aris.modules.reminders.recurrence import RecurrenceRule, next_occurrence

PERMISSION = "reminder.manage_own"
KIND = "reminder.personal.once"
WAKE_CHANNEL = "aris_personal_reminders"
MAX_REMINDER_DAYS = 366
GLOBAL = AccessScope(type="global", id="*")


class ReminderContent(AccessContract):
    due_at: AwareDatetime
    text: str = Field(min_length=1, max_length=1000, repr=False)
    repeat: RecurrenceRule | None = Field(default=None, exclude_if=lambda value: value is None)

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

    @model_validator(mode="after")
    def valid_first_occurrence(self) -> "ReminderContent":
        if self.repeat is not None:
            try:
                before = self.due_at - timedelta(microseconds=1)
            except OverflowError:
                raise ValueError("Choose a valid starting instant") from None
            first = next_occurrence(self.due_at, self.repeat, before)
            if first is None or first.due_at != self.due_at or first.ordinal != 0:
                raise ValueError("Choose a valid first occurrence")
        return self


class CreateReminder(ReminderContent):
    id: UUID


class PreviewReminderCreation(ReminderContent):
    id: UUID | None = None


class PreviewReminderCancellation(AccessContract):
    id: UUID


class PreviewReminderReplacement(AccessContract):
    id: UUID
    replacement_id: UUID | None = None
    due_at: AwareDatetime | None = None
    text: str | None = Field(default=None, min_length=1, max_length=1000, repr=False)
    repeat: RecurrenceRule | None = None
    clear_repeat: bool = Field(default=False, strict=True)

    @field_validator("due_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @field_validator("text")
    @classmethod
    def readable(cls, value: str | None) -> str | None:
        return ReminderContent.readable(value) if value is not None else None

    @model_validator(mode="after")
    def explicit_changes(self) -> "PreviewReminderReplacement":
        if self.repeat is not None and self.clear_repeat:
            raise ValueError("Choose a repeat rule or remove repetition")
        if self.replacement_id == self.id:
            raise ValueError("A replacement must preserve the original reminder record")
        if (
            self.due_at is None
            and self.text is None
            and self.repeat is None
            and not self.clear_repeat
        ):
            raise ValueError("Choose a reminder change")
        return self


class CancelReminder(AccessContract):
    id: UUID
    expected_version: int = Field(ge=1, strict=True)
    expected_series_version: int | None = Field(
        default=None, ge=1, strict=True, exclude_if=lambda value: value is None
    )


class ReplaceReminder(AccessContract):
    previous: CancelReminder
    replacement: CreateReminder

    @model_validator(mode="after")
    def new_identity(self) -> "ReplaceReminder":
        if self.previous.id == self.replacement.id:
            raise ValueError("A replacement must preserve the original reminder record")
        return self


class ReminderQuery(AccessContract):
    state: Literal["upcoming", "history"] = "upcoming"
    after: UUID | None = None
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class RecurrenceView(AccessContract):
    series_id: UUID
    series_version: int = Field(ge=1, strict=True)
    rule: RecurrenceRule
    state: Literal["active", "cancelled", "completed"]
    next_due_at: AwareDatetime | None
    skipped: int = Field(ge=0, strict=True)


class ReminderView(AccessContract):
    id: UUID
    due_at: AwareDatetime
    text: str = Field(repr=False)
    state: Literal["scheduled", "cancelled", "dispatching", "expired"]
    version: int
    created_at: AwareDatetime
    updated_at: AwareDatetime
    delivery: Literal["queued", "running", "delivered", "failed", "uncertain"] | None = None
    repeat: RecurrenceView | None = Field(default=None, exclude_if=lambda value: value is None)


class ReminderPage(AccessContract):
    reminders: tuple[ReminderView, ...]
    next_cursor: UUID | None
    read_at: AwareDatetime


class ReplacedReminder(AccessContract):
    previous: ReminderView
    reminder: ReminderView


class ReminderPreview(AccessContract):
    operation: Literal["create", "cancel", "replace"]
    command: Literal["reminder.create_own", "reminder.cancel_own", "reminder.replace_own"]
    parameters: CreateReminder | CancelReminder | ReplaceReminder = Field(repr=False)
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
        elif self.operation == "cancel":
            valid = (
                self.command == "reminder.cancel_own"
                and isinstance(self.parameters, CancelReminder)
                and self.reminder is not None
                and self.reminder.state == "scheduled"
                and self.parameters.id == self.reminder.id
                and self.parameters.expected_version == self.reminder.version
                and self.parameters.expected_series_version
                == (
                    self.reminder.repeat.series_version
                    if self.reminder.repeat is not None
                    else None
                )
            )
        else:
            valid = (
                self.command == "reminder.replace_own"
                and isinstance(self.parameters, ReplaceReminder)
                and self.reminder is not None
                and self.reminder.state == "scheduled"
                and self.parameters.previous.id == self.reminder.id
                and self.parameters.previous.expected_version == self.reminder.version
                and self.parameters.previous.expected_series_version
                == (self.reminder.repeat.series_version if self.reminder.repeat else None)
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
