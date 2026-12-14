"""Explicit retired source authority; original positions are never rewritten as empty."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.coverage_stream_schemas import CoverageStreamState
from aris.modules.lyra.source_prefix_schemas import SourcePrefixReference
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTracePosition,
    canonical_trace,
    trace_fingerprint,
)
from aris.modules.lyra.usage_intervals import IntervalContract

MAX_METHOD_CLOSURE_BYTES = 524288


class AccountingHandoffClosure(IntervalContract):
    assessment_scope: Literal["sealed_accounting_source_handoff"] = (
        "sealed_accounting_source_handoff"
    )
    original_position_available: Literal[True] = True
    predecessor: ProcessingCoverageConfiguration
    successor: ProcessingCoverageConfiguration
    position: UsageTracePosition
    successor_prefix: SourcePrefixReference
    superseded_stream: CoverageStreamState | None
    before: AwareDatetime
    created_at: AwareDatetime
    event_id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "accounting_source_closure", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_handoff(self) -> "AccountingHandoffClosure":
        old, new, p = self.predecessor, self.successor, self.position
        handoff = new.handoff
        if handoff is None:
            raise ValueError("Accounting source closure needs an explicit successor")
        cutover = handoff.cutover
        if (
            old.handoff is not None
            or old.trace.continuity.owner_accounting != "exclusive"
            or new.trace.continuity.owner_accounting != "independent_users"
            or (old.trace.agent_id, old.trace.node_id, old.gpu_uuids)
            != (new.trace.agent_id, new.trace.node_id, new.gpu_uuids)
            or old.trace.consumer_id == new.trace.consumer_id
            or (
                old.fingerprint,
                old.recording.fingerprint,
                old.recording.timing_fingerprint,
            )
            != (
                handoff.predecessor_configuration_fingerprint,
                handoff.predecessor_posting_configuration_fingerprint,
                handoff.predecessor_timing_fingerprint,
            )
            or p.configuration != old.trace
            or p.record_id is None
            or p.trace is None
            or p.trace.anchor.reference != cutover
            or p.after_seq < cutover.seq
            or p.recorded_at is None
            or p.recorded_at > self.created_at
            or (
                p.residency is not None
                and any(
                    r.last.compute_observed_at > cutover.compute_observed_at
                    for r in p.residency.open_runs
                )
            )
            or self.successor_prefix.configuration_fingerprint != new.trace.fingerprint
            or self.successor_prefix.last_seq <= cutover.seq
            or self.successor_prefix.created_at > self.created_at
            or cutover.compute_observed_at >= self.before
            or self.before > self.created_at
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > MAX_METHOD_CLOSURE_BYTES
        ):
            raise ValueError("Accounting source closure differs from its original handoff")
        stream = self.superseded_stream
        if stream is not None:
            q, pos = stream.plan.request.query, stream.position
            if (
                stream.plan.configuration != old
                or q.owner_id is not None
                or not q.start_at <= cutover.compute_observed_at < q.end_at <= self.before
                or pos.covered_until > cutover.compute_observed_at
                or pos.covered_until == q.end_at
                or pos.requires_rebuild
                or stream.plan.created_at > self.created_at
                or pos.updated_at > self.created_at
                or (pos.source is not None and pos.source.last_seq > p.after_seq)
            ):
                raise ValueError("Superseded journal differs from the exact cutover day")
        return self
