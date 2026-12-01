"""Bound trace progress is historical provenance, never replacement source evidence."""

from typing import Any, Literal

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import (
    StoredTraceConsumption,
    TraceConsumptionReceipt,
    UsageTraceConsumeContext,
    UsageTraceConsumeRequest,
    UsageTracePosition,
    canonical_trace,
    consumption_receipt,
    trace_fingerprint,
)
from aris.modules.lyra.usage_intervals import IntervalContract

MAX_TRACE_PROVENANCE_BYTES = 262144


class TraceRunHeader(IntervalContract):
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    intervals: int = Field(ge=0, le=9223372036854775807, strict=True)
    state: Literal["open", "closed"]


class TraceProvenance(IntervalContract):
    assessment_scope: Literal["retained_trace_progress"] = "retained_trace_progress"
    original_artifact_available: Literal[False] = False
    retirement_eligibility_assessed: Literal[False] = False
    deletion_enabled: Literal[False] = False
    request: UsageTraceConsumeRequest
    context: UsageTraceConsumeContext
    before: UsageTracePosition
    receipt: TraceConsumptionReceipt
    runs: tuple[TraceRunHeader, ...] = Field(max_length=384)
    first_source_at: AwareDatetime
    last_source_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def position(self) -> UsageTracePosition:
        return self.receipt.position

    @model_validator(mode="after")
    def original_progress(self) -> "TraceProvenance":
        before, after, request, receipt = self.before, self.position, self.request, self.receipt
        opened = (
            {run.id: run.intervals for run in after.residency.open_runs} if after.residency else {}
        )
        before_ids = {run.id for run in before.residency.open_runs} if before.residency else set()
        state = (
            "range_end"
            if after.after_seq == request.through_seq
            else "page_end"
            if receipt.source_count == request.limit
            else "gap"
        )
        if (
            receipt.duplicate
            or receipt.id != request.id
            or request.expected_configuration_fingerprint != before.configuration.fingerprint
            or request.expected_revision != before.revision
            or after.configuration != before.configuration
            or after.revision != before.revision + 1
            or after.after_seq - before.after_seq != receipt.source_count
            or receipt.source_count > request.limit
            or after.after_seq > request.through_seq
            or receipt.page_state != state
            or after.recorded_at is None
            or not self.first_source_at <= self.last_source_at <= after.recorded_at
            or (before.recorded_at is not None and before.recorded_at > after.recorded_at)
            or len({run.id for run in self.runs}) != len(self.runs)
            or tuple(sorted(self.runs, key=lambda run: run.id)) != self.runs
            or {run.id: run.intervals for run in self.runs if run.state == "open"} != opened
            or sum(run.state == "closed" for run in self.runs) != receipt.closed_run_count
            or not before_ids <= {run.id for run in self.runs}
            or self.fingerprint != trace_provenance_fingerprint(self)
            or len(canonical_trace(self).encode()) > MAX_TRACE_PROVENANCE_BYTES
        ):
            raise ValueError("Retained trace progress differs from its original success")
        return self


def trace_provenance_fingerprint(value: TraceProvenance) -> str:
    return trace_fingerprint("trace_provenance", canonical_trace(value, exclude={"fingerprint"}))


def capture_trace_provenance(value: StoredTraceConsumption) -> TraceProvenance:
    saved = StoredTraceConsumption.model_validate(value.model_dump(mode="json"))
    sources = [
        time
        for source in saved.sources
        for time in (
            source.reference.observed_at,
            source.reference.received_at,
            *(
                (source.observation.reference.compute_observed_at,)
                if source.observation is not None
                else ()
            ),
        )
    ]
    runs = [
        TraceRunHeader(id=closed.run.id, intervals=closed.run.intervals, state="closed")
        for closed in saved.closed_runs
    ]
    if saved.after_residency is not None:
        runs.extend(
            TraceRunHeader(id=run.id, intervals=run.intervals, state="open")
            for run in saved.after_residency.open_runs
        )
    values: dict[str, Any] = dict(
        request=saved.request,
        context=saved.context,
        before=saved.before,
        receipt=consumption_receipt(saved, duplicate=False),
        runs=tuple(sorted(runs, key=lambda run: run.id)),
        first_source_at=min(sources),
        last_source_at=max(sources),
    )
    unchecked = TraceProvenance.model_construct(**values, fingerprint="0" * 64)
    return TraceProvenance(**values, fingerprint=trace_provenance_fingerprint(unchecked))
