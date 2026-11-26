"""Public current-day processing metadata; it conveys no person's usage or quota."""

from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery

CurrentDayCoverageState = Literal[
    "not_started", "processing", "captured", "requires_review", "newer_than_usage_read"
]


class CurrentDayCoverageQuery(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128)
    timezone: str = Field(min_length=1, max_length=128)
    at: AwareDatetime
    expected_configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class CurrentDayCoverageProgress(IntervalContract):
    assessment_scope: Literal["current_day_source_processing_progress"] = (
        "current_day_source_processing_progress"
    )
    quota_usage_available: Literal[False] = False
    query: CurrentDayCoverageQuery
    day: UsageWindowQuery
    processed_until: AwareDatetime | None
    pending_batches: int | None = Field(ge=0)
    has_unknown: bool | None
    state: CurrentDayCoverageState
    read_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "current_day_coverage_progress", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def honest(self) -> "CurrentDayCoverageProgress":
        if (
            self.day.node_id != self.query.node_id
            or self.day.timezone != self.query.timezone
            or not self.day.start_at <= self.query.at < self.day.end_at
            or self.query.at > self.read_at
            or (self.state == "not_started") != (self.processed_until is None)
            or (self.processed_until is None) != (self.pending_batches is None)
            or (self.processed_until is None) != (self.has_unknown is None)
            or (
                self.processed_until is not None
                and not self.day.start_at
                <= self.processed_until
                <= min(self.day.end_at, self.read_at)
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Day progress differs from its calendar window and stored boundary")
        return self
