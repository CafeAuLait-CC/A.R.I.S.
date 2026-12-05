"""Small persistent health facts; neither residency nor inferred machine availability."""

from datetime import timedelta
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.gpu_presence_schemas import GpuPresenceFrame, GpuPresencePosition
from aris.modules.lyra.hardware_preview import SamplingIncidentPoint
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ, UsageArchiveHeadQuery

MAX_SAMPLING_RECORD_CHARACTERS = 8192
MAX_SAMPLING_POSITION_CHARACTERS = 1048576


class SamplingIncident(IntervalContract):
    source: UsageArchiveHeadQuery
    first_error: SamplingIncidentPoint
    last_error: SamplingIncidentPoint
    independent_errors: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    outcome: Literal["ongoing", "recovered", "observation_gap"]
    recovery: SamplingIncidentPoint | None = None
    recorded_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "gpu_sampling_history", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def observed_boundaries(self) -> "SamplingIncident":
        first, last, recovery = self.first_error, self.last_error, self.recovery
        if (
            not 1 <= int(first.source_seq) <= int(last.source_seq) <= MAX_ARCHIVE_SEQ
            or first.sampled_at > last.sampled_at
            or self.independent_errors > int(last.source_seq) - int(first.source_seq) + 1
            or (first.source_seq == last.source_seq and first != last)
            or (self.outcome == "recovered") != (recovery is not None)
            or (
                recovery is not None
                and (
                    recovery.sampled_at <= last.sampled_at
                    or int(recovery.source_seq) <= int(last.source_seq)
                )
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Sampling incident differs from its observed boundaries")
        return self


class SamplingScanPosition(IntervalContract):
    source: UsageArchiveHeadQuery
    first_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    through_seq: int = Field(ge=0, le=MAX_ARCHIVE_SEQ, strict=True)
    max_gap_seconds: int = Field(default=180, ge=1, le=3600, strict=True)
    high_gpu_at: AwareDatetime | None = None
    high_envelope_at: AwareDatetime | None = None
    high_signature: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    pending_point: SamplingIncidentPoint | None = None
    pending_quality: Literal["ok", "error", "unavailable"] | None = None
    quarantined: bool = False
    conflicted: bool = False
    last_independent_at: AwareDatetime | None = None
    open_incident: SamplingIncident | None = None
    presence: GpuPresencePosition | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    presence_pending: GpuPresenceFrame | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "gpu_sampling_scan", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def coherent_state(self) -> "SamplingScanPosition":
        values = (
            self.high_gpu_at,
            self.high_envelope_at,
            self.high_signature,
            self.pending_point,
            self.pending_quality,
        )
        opened = self.open_incident
        if (
            self.through_seq < self.first_seq - 1
            or (
                any(value is None for value in values)
                and any(value is not None for value in values)
            )
            or (
                self.high_gpu_at is not None
                and self.high_envelope_at is not None
                and self.high_gpu_at > self.high_envelope_at
            )
            or (
                self.last_independent_at is not None
                and (self.high_gpu_at is None or self.last_independent_at > self.high_gpu_at)
            )
            or (
                self.pending_point is not None
                and (
                    self.pending_point.sampled_at != self.high_gpu_at
                    or not self.first_seq <= int(self.pending_point.source_seq) <= self.through_seq
                )
            )
            or (
                opened is not None
                and (
                    opened.source != self.source
                    or opened.outcome != "ongoing"
                    or not self.first_seq
                    <= int(opened.first_error.source_seq)
                    <= int(opened.last_error.source_seq)
                    <= self.through_seq
                    or self.last_independent_at != opened.last_error.sampled_at
                )
            )
            or self.fingerprint != self.content_fingerprint()
            or (self.presence is None and self.presence_pending is not None)
            or len(canonical_trace(self)) > MAX_SAMPLING_POSITION_CHARACTERS
            or (
                self.presence is not None
                and (
                    self.presence.source != self.source
                    or not self.first_seq <= self.presence.first_seq <= self.through_seq + 1
                    or self.presence.max_gap_seconds != self.max_gap_seconds
                    or (
                        self.presence.last_point is not None
                        and int(self.presence.last_point.source_seq) > self.through_seq
                    )
                    or (
                        self.presence_pending is not None
                        and (
                            self.presence_pending.source != self.source
                            or self.presence_pending.point != self.pending_point
                            or int(self.presence_pending.point.source_seq) < self.presence.first_seq
                        )
                    )
                )
            )
        ):
            raise ValueError("Sampling scan position is inconsistent")
        return self

    @property
    def gap(self) -> timedelta:
        return timedelta(seconds=self.max_gap_seconds)


class SamplingScanResult(IntervalContract):
    source: UsageArchiveHeadQuery
    first_seq: int
    through_seq: int
    archive_head: int
    state: Literal["caught_up", "more", "missing"]
    missing_seq: int | None
    incidents_changed: int
    presence_incidents_changed: int = Field(
        default=0, ge=0, strict=True, exclude_if=lambda value: value == 0
    )
