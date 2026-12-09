"""One original closed-day boundary, never a per-capture reconstruction archive."""

from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_stream_calendar import coverage_day_id
from aris.modules.lyra.coverage_stream_schemas import CoverageStreamState
from aris.modules.lyra.source_prefix_schemas import SourcePrefixReference
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_intervals import IntervalContract


class CoverageDaySeal(IntervalContract):
    scope: TraceRetentionPlan
    state: CoverageStreamState
    snapshot_id: UUID
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    work_id: UUID
    work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    closed_receipt_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_prefix: SourcePrefixReference
    before: AwareDatetime
    sealed_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "closed_coverage_day_seal", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def fixed_day(self) -> "CoverageDaySeal":
        plan, position = self.state.plan, self.state.position
        query, config = plan.request.query, plan.configuration
        source, prefix = position.source, self.source_prefix
        if (
            plan.request.id != coverage_day_id(config.fingerprint, query)
            or config.trace != self.scope.trace
            or query.timezone != self.scope.timezone
            or query.end_at > self.before
            or max(plan.created_at, position.updated_at) >= self.before
            or self.sealed_at < self.before
            or position.covered_until != query.end_at
            or position.requires_rebuild
            or not 1 <= position.revision <= 4096
            or source is None
            or prefix.configuration_fingerprint != config.trace.fingerprint
            or (
                prefix.through_revision,
                prefix.last_seq,
                prefix.attestation_id,
                prefix.attestation_fingerprint,
            )
            != (source.revision, source.last_seq, source.id, source.fingerprint)
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 65536
        ):
            raise ValueError("Coverage day seal differs from its original saved source")
        return self
