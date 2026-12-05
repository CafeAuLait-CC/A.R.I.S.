"""Source continuity facts without an original position or named residency history."""

from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import UsageTraceConfiguration
from aris.modules.lyra.usage_intervals import IntervalContract

if TYPE_CHECKING:
    from aris.modules.lyra.trace_consumer_schemas import StoredTraceConsumption
    from aris.modules.lyra.trace_provenance import TraceProvenance
    from aris.modules.lyra.trace_retirement_schemas import TraceRetirement


class TraceProgressReference(IntervalContract):
    assessment_scope: Literal["source_progress_reference"] = "source_progress_reference"
    original_position_available: Literal[False] = False
    configuration: UsageTraceConfiguration
    record_id: UUID
    record_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    before_after_seq: int = Field(ge=0, le=9223372036854775807, strict=True)
    after_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    source_count: int = Field(ge=1, le=128, strict=True)
    recorded_at: AwareDatetime
    trace_anchor_seq: int | None = Field(default=None, ge=1, strict=True)
    earliest_open_run_seq: int | None = Field(default=None, ge=1, strict=True)
    open_run_count: int = Field(ge=0, le=128, strict=True)

    @model_validator(mode="after")
    def exact_progress(self) -> "TraceProgressReference":
        if (
            self.after_seq - self.before_after_seq != self.source_count
            or self.before_after_seq < self.configuration.initial_after_seq
            or (self.earliest_open_run_seq is None) != (self.open_run_count == 0)
            or any(
                value is not None and value > self.after_seq
                for value in (self.trace_anchor_seq, self.earliest_open_run_seq)
            )
        ):
            raise ValueError("Source progress reference differs from its exact sequence range")
        return self

    def earliest_replay_source(self) -> int | None:
        values = [v for v in (self.trace_anchor_seq, self.earliest_open_run_seq) if v is not None]
        return min(values, default=None)


def trace_progress_reference(
    value: "StoredTraceConsumption | TraceProvenance",
) -> TraceProgressReference:
    from aris.modules.lyra.trace_provenance import TraceProvenance

    position = value.position
    runs = position.residency.open_runs if position.residency is not None else ()
    source_count = (
        value.receipt.source_count if isinstance(value, TraceProvenance) else len(value.sources)
    )
    if position.record_id is None or position.fingerprint is None or position.recorded_at is None:
        raise ValueError("An uncommitted source position cannot become a reference")
    return TraceProgressReference(
        configuration=position.configuration,
        record_id=position.record_id,
        record_fingerprint=position.fingerprint,
        revision=position.revision,
        before_after_seq=value.before.after_seq,
        after_seq=position.after_seq,
        source_count=source_count,
        recorded_at=position.recorded_at,
        trace_anchor_seq=position.trace.anchor.reference.seq
        if position.trace is not None
        else None,
        earliest_open_run_seq=min((run.first.seq for run in runs), default=None),
        open_run_count=len(runs),
    )


class TraceRetirementReference(IntervalContract):
    assessment_scope: Literal["trace_retirement_source_reference"] = (
        "trace_retirement_source_reference"
    )
    original_position_available: Literal[False] = False
    source: TraceProgressReference
    retirement_id: UUID
    retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    work_id: UUID
    retired_at: AwareDatetime

    @model_validator(mode="after")
    def original_success(self) -> "TraceRetirementReference":
        if self.retired_at < self.source.recorded_at:
            raise ValueError("Source retirement predates original recording")
        return self


def trace_retirement_reference(value: "TraceRetirement") -> TraceRetirementReference:
    return TraceRetirementReference(
        source=trace_progress_reference(value.provenance),
        retirement_id=value.id,
        retirement_fingerprint=value.fingerprint,
        provenance_fingerprint=value.provenance.fingerprint,
        work_id=value.work_id,
        retired_at=value.retired_at,
    )
