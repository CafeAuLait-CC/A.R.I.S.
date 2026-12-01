"""Segment bodies can expire only behind their own verified trace retirement."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.segment_provenance import SegmentSetProvenance
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.trace_retirement_schemas import TraceRetirement
from aris.modules.lyra.usage_intervals import IntervalContract


class SegmentSetRetirement(IntervalContract):
    assessment_scope: Literal["retired_residency_segment_set"] = "retired_residency_segment_set"
    work_id: UUID
    trace_retirement_id: UUID
    trace_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    provenance: SegmentSetProvenance
    retired_at: AwareDatetime
    original_canonical_bytes: int = Field(ge=1, le=8388608, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def id(self) -> UUID:
        return uuid5(self.trace_retirement_id, "segments/" + str(self.provenance.request.id))

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "segment_set_retirement", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def bounded(self) -> "SegmentSetRetirement":
        if (
            self.retired_at < self.provenance.created_at
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 8192
        ):
            raise ValueError("Retired segment metadata differs from its original artifact")
        return self

    def require_source(self, original: TraceRetirement) -> None:
        header, source = self.provenance, original.provenance
        if (
            self.work_id != original.work_id
            or self.trace_retirement_id != original.id
            or self.trace_retirement_fingerprint != original.fingerprint
            or self.retired_at < original.retired_at
            or header.source_record_id != source.receipt.id
            or header.consumer_id != source.position.configuration.consumer_id
            or header.configuration_fingerprint != source.position.configuration.fingerprint
            or header.source_revision != source.position.revision
            or header.source_first_seq != source.before.after_seq + 1
            or header.source_last_seq != source.position.after_seq
            or source.position.recorded_at is None
            or header.analyzed_at < source.position.recorded_at
        ):
            raise ValueError("Retired segments differ from the verified original trace")


class SegmentSetTombstone(IntervalContract):
    assessment_scope: Literal["retired_residency_segment_set"] = "retired_residency_segment_set"
    set_id: UUID
    retirement_id: UUID
    provenance_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def segment_tombstone(value: SegmentSetRetirement) -> str:
    return canonical_trace(
        SegmentSetTombstone(
            set_id=value.provenance.request.id,
            retirement_id=value.id,
            provenance_fingerprint=value.provenance.fingerprint,
        )
    )
