"""A published-week maintenance cursor is separate from usage authority."""

from datetime import date
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery

WorkState = Literal["ready", "running", "waiting", "completed", "failed"]
WorkStage = Literal["verify", "proofs", "payloads", "receipts", "done", "details"]
RETRYABLE_RETENTION_REASONS = frozenset({"RETRYABLE_DATABASE_ERROR", "DEPENDENCY_UNAVAILABLE"})


ReviewChange = Literal["selection", "seal", "shared_review", "accounting_source"]
REVIEW_WAIT_REASONS: dict[ReviewChange, tuple[str, ...]] = {
    "selection": (
        "WAITING_DAY_LEDGER_REVIEW",
        "WAITING_SHARED_SOURCE_SEAL",
        "WAITING_SHARED_WEEK_REVIEW",
    ),
    "seal": ("WAITING_SHARED_SOURCE_SEAL",),
    "shared_review": ("WAITING_SHARED_WEEK_REVIEW",),
    "accounting_source": ("WAITING_SUCCESSOR_CHECKPOINT",),
}
REVIEW_WAIT_BLOCKERS = {
    "WAITING_SHARED_SOURCE_SEAL": "historical_shared_cells_unsealed",
    "WAITING_DAY_LEDGER_REVIEW": "selected_day_ledger_changed",
}


def waits_for_review(
    reason: str | None, detail: dict[str, JsonValue], change: ReviewChange
) -> bool:
    eligible = REVIEW_WAIT_REASONS[change]
    if reason == "WAITING_SOURCE_PROGRESS":
        blockers = detail.get("blockers")
        if change == "accounting_source":
            return isinstance(blockers, list) and any(
                b in blockers
                for b in (
                    "unprocessed_packets",
                    "week_overlaps_required_source",
                    "active_trace_or_open_run",
                    "checkpoint_replay_anchor",
                    "pending_recording_or_retained_build_source",
                )
            )
        return isinstance(blockers, list) and any(
            blocker in blockers
            for wait, blocker in REVIEW_WAIT_BLOCKERS.items()
            if wait in eligible
        )
    return reason in eligible


class RetryWeekRetention(IntervalContract):
    work_id: UUID
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    week: date
    expected_updated_at: AwareDatetime
    expected_attempt: int = Field(ge=1, le=2147483647, strict=True)

    @model_validator(mode="after")
    def monday_week(self) -> "RetryWeekRetention":
        if self.week.weekday() != 0:
            raise ValueError("Retention retry requires a Monday week")
        return self


class RetentionStatusBinding(IntervalContract):
    source: UsageArchiveHeadQuery
    plan_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)
    automatic_configured: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def unique_plans(self) -> "RetentionStatusBinding":
        if len(set(self.plan_ids)) != len(self.plan_ids):
            raise ValueError("Retention status requires distinct configured plans")
        return self


class WeekRetentionRequest(IntervalContract):
    plan_id: UUID
    definition_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source: UsageArchiveHeadQuery
    week: date
    report_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def bounded_input(self) -> "WeekRetentionRequest":
        if self.week.weekday() != 0 or len(canonical_trace(self).encode()) > 4096:
            raise ValueError("retention work requires one bounded Monday report")
        return self

    @property
    def id(self) -> UUID:
        return uuid5(NAMESPACE_URL, "aris.lyra.week-retention/" + self.fingerprint)

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("week_retention_request", canonical_trace(self))


class WeekRetentionWork(IntervalContract):
    request: WeekRetentionRequest
    state: WorkState
    stage: WorkStage
    attempts: int = Field(ge=0, le=2147483647, strict=True)
    consecutive_failures: int = Field(ge=0, le=3, strict=True)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    available_at: AwareDatetime | None
    lease_token: UUID | None = None
    lease_expires_at: AwareDatetime | None = None
    reason: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]+$", max_length=64)
    detail: dict[str, JsonValue] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def coherent(self) -> "WeekRetentionWork":
        running = self.state == "running"
        terminal = self.state in {"completed", "failed"}
        if (
            running != (self.lease_token is not None)
            or running != (self.lease_expires_at is not None)
            or (self.available_at is None) != terminal
            or (self.stage == "done") != (self.state == "completed")
            or (self.reason is not None) != (self.state in {"waiting", "failed"})
            or self.updated_at < self.created_at
            or (self.available_at is not None and self.available_at < self.created_at)
            or (running and self.available_at != self.lease_expires_at)
            or (
                running
                and self.lease_expires_at is not None
                and self.lease_expires_at <= self.updated_at
            )
        ):
            raise ValueError("retention work has inconsistent progress or lease")
        return self


class RetentionWorkClaim(IntervalContract):
    request: WeekRetentionRequest
    lease_token: UUID
    expires_at: AwareDatetime
    attempt: int = Field(ge=1, strict=True)
    stage: WorkStage
    consecutive_failures: int = Field(ge=0, le=3, strict=True)


class RetentionStep(IntervalContract):
    state: Literal["ready", "waiting", "completed", "failed"]
    stage: WorkStage
    next_due_at: AwareDatetime | None = None
    reason: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]+$", max_length=64)
    detail: dict[str, JsonValue] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def bounded_result(self) -> "RetentionStep":
        if (
            (self.stage == "done") != (self.state == "completed")
            or (self.reason is not None) != (self.state in {"waiting", "failed"})
            or (self.state == "waiting" and self.next_due_at is None)
            or (self.state in {"completed", "failed"} and self.next_due_at is not None)
            or len(canonical_trace(self).encode()) > 4096
        ):
            raise ValueError("retention step has an invalid bounded outcome")
        return self


class RetentionWorkTick(IntervalContract):
    state: Literal["idle", "ready", "waiting", "completed", "failed", "lost_claim"]
    work_id: UUID | None = None
    stage: WorkStage | None = None
    reason: str | None = None
    detail: dict[str, JsonValue] = Field(default_factory=dict, repr=False)
    next_due_at: AwareDatetime | None = None
