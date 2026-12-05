"""A GPU absent from verified inventory is not proof of failure, downtime or user usage."""

from typing import Literal

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.modules.lyra.hardware_preview import SamplingIncidentPoint
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ, UsageArchiveHeadQuery

MAX_PRESENCE_STATE_BYTES = 524288


class GpuPresenceLabel(IntervalContract):
    gpu_uuid: str = Field(min_length=1, max_length=128)
    index: int = Field(ge=0, strict=True)


class GpuPresenceFrame(IntervalContract):
    """Caller has verified and finalized this independent original component frame."""

    source: UsageArchiveHeadQuery
    point: SamplingIncidentPoint
    quality: Literal["ok", "unavailable"]
    inventory: tuple[GpuPresenceLabel, ...] | None = Field(default=None, max_length=64)

    @field_validator("inventory")
    @classmethod
    def distinct_cards(
        cls, values: tuple[GpuPresenceLabel, ...] | None
    ) -> tuple[GpuPresenceLabel, ...] | None:
        if values is None:
            return None
        if len({value.gpu_uuid for value in values}) != len(values) or len(
            {value.index for value in values}
        ) != len(values):
            raise ValueError("Presence inventory requires distinct UUIDs and device indexes")
        return tuple(sorted(values, key=lambda value: value.gpu_uuid))

    @model_validator(mode="after")
    def original_quality(self) -> "GpuPresenceFrame":
        if (self.quality == "ok") != (self.inventory is not None) or int(
            self.point.source_seq
        ) > MAX_ARCHIVE_SEQ:
            raise ValueError("Unavailable GPU sampling cannot assert an empty inventory")
        return self

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("gpu_presence_frame", canonical_trace(self))


class GpuPresenceIncident(IntervalContract):
    source: UsageArchiveHeadQuery
    gpu: GpuPresenceLabel
    previous_present: SamplingIncidentPoint
    first_missing: SamplingIncidentPoint
    last_missing: SamplingIncidentPoint
    independent_missing: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    outcome: Literal["ongoing", "recovered", "observation_gap"]
    recovery: SamplingIncidentPoint | None = None
    observation_lost: SamplingIncidentPoint | None = None
    recorded_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "gpu_presence_incident", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_boundaries(self) -> "GpuPresenceIncident":
        before, first, last = self.previous_present, self.first_missing, self.last_missing
        closing = self.recovery or self.observation_lost
        if (
            not 1
            <= int(before.source_seq)
            < int(first.source_seq)
            <= int(last.source_seq)
            <= MAX_ARCHIVE_SEQ
            or not before.sampled_at < first.sampled_at <= last.sampled_at
            or self.independent_missing > int(last.source_seq) - int(first.source_seq) + 1
            or (first.source_seq == last.source_seq and first != last)
            or (self.outcome == "recovered") != (self.recovery is not None)
            or (self.outcome == "observation_gap") != (self.observation_lost is not None)
            or (self.recovery is not None and self.observation_lost is not None)
            or (
                closing is not None
                and (
                    closing.sampled_at <= last.sampled_at
                    or int(closing.source_seq) <= int(last.source_seq)
                )
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("GPU presence incident differs from its original observed boundaries")
        return self


class TrackedGpuPresence(IntervalContract):
    gpu: GpuPresenceLabel
    last_present: SamplingIncidentPoint
    open_incident: GpuPresenceIncident | None = None

    @model_validator(mode="after")
    def same_card(self) -> "TrackedGpuPresence":
        opened = self.open_incident
        if opened is not None and (
            opened.gpu != self.gpu
            or opened.outcome != "ongoing"
            or opened.previous_present != self.last_present
        ):
            raise ValueError("Tracked GPU differs from its last presence and open incident")
        return self


class GpuPresencePosition(IntervalContract):
    source: UsageArchiveHeadQuery
    first_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    max_gap_seconds: int = Field(default=180, ge=1, le=3600, strict=True)
    last_point: SamplingIncidentPoint | None = None
    last_frame_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    cards: tuple[TrackedGpuPresence, ...] = Field(default=(), max_length=128)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("cards")
    @classmethod
    def bounded_cards(
        cls, values: tuple[TrackedGpuPresence, ...]
    ) -> tuple[TrackedGpuPresence, ...]:
        if len({value.gpu.gpu_uuid for value in values}) != len(values):
            raise ValueError("Presence state contains duplicate GPU UUIDs")
        return tuple(sorted(values, key=lambda value: value.gpu.gpu_uuid))

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "gpu_presence_position", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_progress(self) -> "GpuPresencePosition":
        last = self.last_point
        if (
            (last is None) != (self.last_frame_fingerprint is None)
            or (last is None and self.cards)
            or (last is not None and int(last.source_seq) < self.first_seq)
            or any(
                last is None
                or not self.first_seq <= int(card.last_present.source_seq) <= int(last.source_seq)
                or card.last_present.sampled_at > last.sampled_at
                or (
                    card.open_incident is not None
                    and (
                        card.open_incident.source != self.source
                        or (
                            card.open_incident.first_missing.sampled_at
                            - card.last_present.sampled_at
                        ).total_seconds()
                        > self.max_gap_seconds
                        or int(card.open_incident.last_missing.source_seq) > int(last.source_seq)
                        or card.open_incident.last_missing.sampled_at > last.sampled_at
                    )
                )
                for card in self.cards
            )
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > MAX_PRESENCE_STATE_BYTES
        ):
            raise ValueError("GPU presence state differs from its bounded original progress")
        return self


class GpuPresenceHistory(IntervalContract):
    first_seq: int | None = None
    through_seq: int = Field(ge=0, le=MAX_ARCHIVE_SEQ, strict=True)
    last_confirmed_at: AwareDatetime | None = None
    records: tuple[GpuPresenceIncident, ...] = Field(default=(), max_length=33)
