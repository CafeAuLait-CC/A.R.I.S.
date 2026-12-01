"""Expire legacy interval bodies while preserving their exact original summaries."""

from datetime import date, timedelta
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_provenance import WindowSnapshotProvenance


class WindowDetailRetirement(IntervalContract):
    assessment_scope: Literal["retired_legacy_window_detail"] = "retired_legacy_window_detail"
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan: TraceRetentionPlan
    week: date
    report_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    provenance: WindowSnapshotProvenance
    rollup_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    rollup_created: bool = Field(strict=True)
    build_plan_id: UUID
    build_seal_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    parent_completed_at: AwareDatetime
    retired_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def id(self) -> UUID:
        return uuid5(self.work_id, "legacy-window/" + str(self.provenance.snapshot_id))

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "window_detail_retirement", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def fixed_source_and_period(self) -> "WindowDetailRetirement":
        p, plan = self.provenance, self.plan
        if self.week > date.max - timedelta(weeks=53):
            raise ValueError("Historical window requires a bounded calendar week")
        bounds = calendar_boundaries(self.week, self.week + timedelta(days=6), plan.timezone)
        if (
            self.week.weekday() != 0
            or p.query.owner_id is not None
            or p.query.node_id != plan.source.node_id
            or p.query.timezone != plan.timezone
            or p.source.query != plan.source
            or p.configuration.trace != plan.trace
            or not bounds[0] <= p.query.start_at < p.query.end_at <= bounds[-1]
            or p.created_at > self.parent_completed_at
            or self.retired_at < max(plan.eligible_at(self.week), self.parent_completed_at)
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 73728
        ):
            raise ValueError("Retired historical window differs from its checked week")
        return self


class WindowDetailTombstone(IntervalContract):
    assessment_scope: Literal["retired_legacy_window_detail"] = "retired_legacy_window_detail"
    snapshot_id: UUID
    retirement_id: UUID
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def window_tombstone(value: WindowDetailRetirement) -> str:
    return canonical_trace(
        WindowDetailTombstone(
            snapshot_id=value.provenance.snapshot_id,
            retirement_id=value.id,
            provenance_fingerprint=value.provenance.fingerprint,
        )
    )
