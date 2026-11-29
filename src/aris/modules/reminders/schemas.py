import hashlib
import json
from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, field_validator

from aris.core.access.schemas import AccessContract, AccessScope

PERMISSION = "reminder.manage_own"
KIND = "reminder.personal.once"
WAKE_CHANNEL = "aris_personal_reminders"
GLOBAL = AccessScope(type="global", id="*")


class CreateReminder(AccessContract):
    id: UUID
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


def fingerprint(request: CreateReminder, owner: UUID, namespace: str) -> str:
    value = [str(owner), namespace, request.model_dump(mode="json")]
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def event_id(id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, "aris.personal.reminder/" + str(id))
