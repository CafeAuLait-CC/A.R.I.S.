"""Retired trace bodies retain exact progress, not fresh measurement authority."""

from datetime import date, timedelta
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.source_prefix_schemas import SourcePrefixReference
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConfiguration,
    canonical_trace,
    trace_fingerprint,
)
from aris.modules.lyra.trace_provenance import TraceProvenance
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract


class TraceRetentionPlan(DerivationRetentionPlan):
    trace: UsageTraceConfiguration

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("trace_retention_plan_v1", canonical_trace(self))

    @model_validator(mode="after")
    def same_source(self) -> "TraceRetentionPlan":
        if (self.trace.agent_id, self.trace.node_id) != (self.source.agent_id, self.source.node_id):
            raise ValueError("Trace maintenance must name the configured original source")
        return self


class TraceRetirement(IntervalContract):
    assessment_scope: Literal["retired_trace_artifact"] = "retired_trace_artifact"
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan: TraceRetentionPlan
    week: date
    provenance: TraceProvenance
    source_retired_through_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    prefix: SourcePrefixReference
    retired_at: AwareDatetime
    original_canonical_bytes: int = Field(ge=1, le=1048576, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def id(self) -> UUID:
        return uuid5(self.work_id, "trace/" + str(self.provenance.receipt.id))

    def content_fingerprint(self) -> str:
        return trace_fingerprint("trace_retirement", canonical_trace(self, exclude={"fingerprint"}))

    @model_validator(mode="after")
    def exact_old_source(self) -> "TraceRetirement":
        p, prefix, plan = self.provenance, self.prefix, self.plan
        original_at = p.position.recorded_at
        bounds = calendar_boundaries(self.week, self.week + timedelta(days=6), plan.timezone)
        if (
            self.week.weekday() != 0
            or p.before.configuration != plan.trace
            or p.position.after_seq > self.source_retired_through_seq
            or p.position.revision > prefix.through_revision
            or p.position.after_seq > prefix.last_seq
            or prefix.configuration_fingerprint != plan.trace.fingerprint
            or (prefix.max_observed_at is not None and prefix.max_observed_at >= bounds[-1])
            or not bounds[0]
            <= p.first_source_at
            <= p.last_source_at
            < bounds[-1] - timedelta(seconds=60)
            or original_at is None
            or self.retired_at < max(plan.eligible_at(self.week), prefix.created_at, original_at)
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 270336
        ):
            raise ValueError("Retired trace differs from its original bound progress")
        return self


class TraceTombstone(IntervalContract):
    assessment_scope: Literal["retired_trace_artifact"] = "retired_trace_artifact"
    record_id: UUID
    retirement_id: UUID
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def trace_tombstone(value: TraceRetirement) -> str:
    return canonical_trace(
        TraceTombstone(
            record_id=value.provenance.receipt.id,
            retirement_id=value.id,
            provenance_fingerprint=value.provenance.fingerprint,
        )
    )
