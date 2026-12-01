"""A small saved segment header is provenance, never replacement sampling evidence."""

import json
from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.segment_store_schemas import (
    RecordResidencySegments,
    StoredResidencySegmentSet,
    segment_index_identity,
)
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class SegmentIndexHeader(IntervalContract):
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    set_id: UUID
    segment_index: int = Field(ge=0, lt=16384, strict=True)
    consumer_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    interval_offset: int = Field(ge=0, le=9223372036854775807, strict=True)
    through_interval: int = Field(ge=1, le=9223372036854775807, strict=True)
    first_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    last_seq: int = Field(ge=1, le=9223372036854775807, strict=True)

    @model_validator(mode="after")
    def increasing(self) -> "SegmentIndexHeader":
        if (
            not self.interval_offset < self.through_interval <= self.interval_offset + 128
            or self.last_seq <= self.first_seq
        ):
            raise ValueError("Retained segment index differs from its original interval")
        return self


def segment_index_header(value: StoredResidencySegmentSet, index: int) -> SegmentIndexHeader:
    segment = value.analysis.segments[index]
    return SegmentIndexHeader(
        id=segment_index_identity(value.request.id, segment),
        set_id=value.request.id,
        segment_index=index,
        consumer_id=value.analysis.attestation.consumer_id,
        run_id=segment.run_at_segment_end.id,
        interval_offset=segment.interval_offset,
        through_interval=segment.run_at_segment_end.intervals,
        first_seq=segment.first.seq,
        last_seq=segment.last.seq,
    )


def segment_index_fingerprint(rows: Sequence[SegmentIndexHeader]) -> str:
    body = json.dumps(
        [row.model_dump(mode="json") for row in rows],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return trace_fingerprint("retained_segment_index", body)


class SegmentSetProvenance(IntervalContract):
    assessment_scope: Literal["retained_segment_set_provenance"] = "retained_segment_set_provenance"
    original_artifact_available: Literal[False] = False
    retirement_eligibility_assessed: Literal[False] = False
    deletion_enabled: Literal[False] = False
    request: RecordResidencySegments
    event_id: UUID
    source_record_id: UUID
    consumer_id: str = Field(min_length=1, max_length=128)
    configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    source_first_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    source_last_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    segment_count: int = Field(ge=0, le=16384, strict=True)
    index_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    analysis_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    analyzed_at: AwareDatetime
    created_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def fixed_origin(self) -> "SegmentSetProvenance":
        if (
            not self.source_first_seq <= self.source_last_seq < self.source_first_seq + 128
            or self.analyzed_at > self.created_at
            or (self.segment_count == 0 and self.index_fingerprint != segment_index_fingerprint(()))
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 4096
        ):
            raise ValueError("Retained segment metadata differs from its original source")
        return self

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "segment_set_provenance", canonical_trace(self, exclude={"fingerprint"})
        )


def capture_segment_provenance(value: StoredResidencySegmentSet) -> SegmentSetProvenance:
    saved = StoredResidencySegmentSet.model_validate(value.model_dump(mode="json"))
    analysis, attestation = saved.analysis, saved.analysis.attestation
    fields: dict[str, Any] = dict(
        request=saved.request,
        event_id=saved.event_id,
        source_record_id=attestation.request.record_id,
        consumer_id=attestation.consumer_id,
        configuration_fingerprint=attestation.configuration_fingerprint,
        source_revision=attestation.revision,
        source_first_seq=attestation.first_seq,
        source_last_seq=attestation.last_seq,
        segment_count=len(analysis.segments),
        index_fingerprint=segment_index_fingerprint(
            tuple(segment_index_header(saved, index) for index in range(len(analysis.segments)))
        ),
        analysis_fingerprint=analysis.fingerprint,
        original_fingerprint=saved.fingerprint,
        analyzed_at=analysis.read_at,
        created_at=saved.created_at,
    )
    unchecked = SegmentSetProvenance.model_construct(**fields, fingerprint="0" * 64)
    return SegmentSetProvenance(**fields, fingerprint=unchecked.content_fingerprint())
