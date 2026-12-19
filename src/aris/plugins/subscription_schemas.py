"""Owner-confirmed schedules pin one read declaration; no model or command authority."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.schemas import AccessContract
from aris.core.notifications.schemas import NoticeContent
from aris.modules.reminders.recurrence import RecurrenceRule, next_occurrence
from aris.plugins.host import RunReadWorkflow
from aris.plugins.manifest import canonical

PERMISSION = "reminder.manage_own"
WAKE_CHANNEL = "aris_personal_reminders"
SUBSCRIPTION_CAPABILITIES = frozenset(
    {"vega.hardware.general", "lyra.usage.mine", "nova.reservations.mine", "nova.quota.mine"}
)
SubscriptionState = Literal["active", "stopped", "paused", "completed"]
NotificationMode = Literal[
    "always", "on_change", "quota_milestones", "if_pending", "if_idle", "if_upcoming"
]
EMPTY_AGENDA = "NO_UPCOMING_RESERVATIONS"
EMPTY_DIGEST = "NO_PENDING_REMINDERS"
UNCHANGED = "SUMMARY_UNCHANGED"
QUOTA_SILENT = frozenset({"QUOTA_BELOW", "QUOTA_UNAVAILABLE", "QUOTA_ALREADY_NOTIFIED"})
GPU_SILENT = frozenset({"ALL_GPUS_BUSY", "GPU_IDLE_UNKNOWN"})
SILENT_RESULTS = QUOTA_SILENT | GPU_SILENT | {UNCHANGED, EMPTY_DIGEST, EMPTY_AGENDA}
RunState = Literal["pending", "running", "retry", "ready", "unavailable", "cancelled", "skipped"]


class SubscriptionSource(AccessContract):
    plugin_id: str = Field(pattern=r"^plugin\.[a-z][a-z0-9_.-]{0,79}$")
    version: str = Field(min_length=1, max_length=32)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=0, strict=True)


class CreateReadSubscription(AccessContract):
    id: UUID
    source: SubscriptionSource
    parameters: dict[str, str] = Field(default_factory=dict, max_length=8, repr=False)
    first_at: AwareDatetime
    repeat: RecurrenceRule
    # Keep existing command payloads, pending confirmations and stored fingerprints identical.
    notify: NotificationMode = Field(default="always", exclude_if=lambda value: value == "always")

    @field_validator("first_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def bounded_calendar(self) -> "CreateReadSubscription":
        if self.notify == "if_idle" and (
            self.source.plugin_id != "plugin.aris.node_status"
            or self.source.revision != 0
            or set(self.parameters) != {"node_id"}
        ):
            raise ValueError("Idle notifications require the built-in GPU status query")
        if self.notify == "if_upcoming" and (
            self.source.plugin_id != "plugin.aris.own_agenda"
            or self.source.revision != 0
            or self.parameters
        ):
            raise ValueError("Agenda notifications require the built-in personal agenda query")
        if self.notify == "if_pending" and (
            self.source.plugin_id != "plugin.aris.own_reminders"
            or self.source.revision != 0
            or self.parameters
        ):
            raise ValueError("Pending notifications require the built-in personal reminder query")
        if self.notify == "quota_milestones" and (
            self.source.plugin_id != "plugin.aris.own_quota"
            or self.source.revision != 0
            or set(self.parameters) != {"node_id"}
        ):
            raise ValueError("Quota notifications require the built-in personal quota query")
        if (
            any(not value or len(value) > 128 for value in self.parameters.values())
            or len(canonical(self.parameters).encode()) > 16384
        ):
            raise ValueError("Choose bounded workflow parameters")
        try:
            first = next_occurrence(
                self.first_at, self.repeat, self.first_at - timedelta(microseconds=1)
            )
        except OverflowError:
            raise ValueError("Choose a valid first occurrence") from None
        if first is None or first.ordinal != 0 or first.due_at != self.first_at:
            raise ValueError("Choose the first valid wall-clock occurrence")
        return self

    @property
    def workflow(self) -> RunReadWorkflow:
        return RunReadWorkflow(
            plugin_id=self.source.plugin_id,
            version=self.source.version,
            fingerprint=self.source.fingerprint,
            parameters=dict(self.parameters),
        )


class StopReadSubscription(AccessContract):
    id: UUID
    expected_version: int = Field(ge=1, strict=True)


class SubscriptionDraft(AccessContract):
    id: UUID
    workflow: RunReadWorkflow
    first_at: AwareDatetime
    repeat: RecurrenceRule
    notify: NotificationMode = "always"


class SubscriptionUpgrade(AccessContract):
    source: SubscriptionSource
    name: str = Field(min_length=1, max_length=96)


class RescheduleReadSubscription(AccessContract):
    previous: StopReadSubscription
    replacement: CreateReadSubscription
    upgrade: SubscriptionUpgrade | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def distinct_plan(self) -> "RescheduleReadSubscription":
        if self.previous.id == self.replacement.id:
            raise ValueError("A revised calendar must retain its original plan separately")
        return self


class SubscriptionRescheduleDraft(AccessContract):
    previous: StopReadSubscription
    replacement_id: UUID
    first_at: AwareDatetime
    repeat: RecurrenceRule
    notify: NotificationMode | None = None
    upgrade: SubscriptionUpgrade | None = None


class SubscriptionQuery(AccessContract):
    state: Literal["current", "history"] = "current"
    before: UUID | None = None
    limit: int = Field(default=20, ge=1, le=20, strict=True)


class SubscriptionPreview(AccessContract):
    command: Literal["plugin.create_read_subscription"] = "plugin.create_read_subscription"
    request: CreateReadSubscription = Field(repr=False)
    name: str = Field(min_length=1, max_length=96)
    capabilities: tuple[str, ...] = Field(min_length=1, max_length=4)


class QuotaMilestone(AccessContract):
    week_start: AwareDatetime | None
    week_end: AwareDatetime | None
    level: Literal["unknown", "below", "80", "100"]

    @model_validator(mode="after")
    def matching_week(self) -> "QuotaMilestone":
        if self.level == "unknown":
            if self.week_start is not None or self.week_end is not None:
                raise ValueError("Unavailable quota has no milestone period")
        elif self.week_start is None or self.week_end is None or self.week_start >= self.week_end:
            raise ValueError("Quota week required")
        return self


class IdleNotice(AccessContract):
    content: NoticeContent
    node_id: str
    state: Literal["idle", "busy", "unknown"]

    @property
    def silence_reason(self) -> str | None:
        return {"busy": "ALL_GPUS_BUSY", "unknown": "GPU_IDLE_UNKNOWN"}.get(self.state)


class QuotaNotice(AccessContract):
    content: NoticeContent
    milestone: QuotaMilestone


class SubscriptionResult(AccessContract):
    milestone: QuotaMilestone | None = Field(default=None, exclude=True)
    run_id: UUID
    scheduled_for: AwareDatetime
    read_at: AwareDatetime | None
    state: RunState
    reason: str | None = Field(default=None, max_length=64)
    content: NoticeContent | None = None
    delivery_state: str | None = None


class SubscriptionResultsQuery(AccessContract):
    id: UUID
    before_ordinal: int | None = Field(default=None, ge=0, le=9223372036854775807, strict=True)
    limit: int = Field(default=8, ge=1, le=8, strict=True)


class SubscriptionResultsPage(AccessContract):
    subscription_id: UUID
    name: str = Field(min_length=1, max_length=96)
    timezone: str
    results: tuple[SubscriptionResult, ...] = Field(max_length=8)
    next_before_ordinal: int | None = Field(ge=0)
    read_at: AwareDatetime


class SubscriptionView(AccessContract):
    id: UUID
    source: SubscriptionSource
    name: str
    parameters: dict[str, str] = Field(repr=False)
    first_at: AwareDatetime
    repeat: RecurrenceRule
    notify: NotificationMode = "always"
    state: SubscriptionState
    version: int = Field(ge=1)
    next_due_at: AwareDatetime | None
    skipped: int = Field(ge=0)
    reason: str | None
    last_result: SubscriptionResult | None = None
    upgrade: SubscriptionUpgrade | None = Field(default=None, exclude_if=lambda v: v is None)
    source_issue: Literal["unavailable", "incompatible"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    created_at: AwareDatetime
    updated_at: AwareDatetime


class SubscriptionPage(AccessContract):
    subscriptions: tuple[SubscriptionView, ...] = Field(max_length=20)
    next_before: UUID | None


class SubscriptionReschedulePreview(AccessContract):
    command: Literal["plugin.reschedule_read_subscription"] = "plugin.reschedule_read_subscription"
    request: RescheduleReadSubscription = Field(repr=False)
    previous: SubscriptionView


class SubscriptionRescheduleResult(AccessContract):
    previous: SubscriptionView
    replacement: SubscriptionView


def subscription_run_id(subscription: UUID, ordinal: int) -> UUID:
    return uuid5(subscription, "read-subscription/" + str(ordinal))


def subscription_notice_id(run: UUID) -> UUID:
    return uuid5(run, "read-subscription-notice")
