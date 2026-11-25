from datetime import timedelta
from typing import Any, Literal, cast

from pydantic import (
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from aris.modules.lyra.reporting_gaps import ReportingGap, ReportingPoint
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ, UsageArchiveHeadQuery

MAX_SAVED_GAPS = 128
MAX_GAP_RECORD_CHARACTERS = 4096


class StoredReportingGap(IntervalContract):
    source: UsageArchiveHeadQuery
    gap: ReportingGap
    threshold_seconds: int = Field(ge=1, le=3600, strict=True)
    recorded_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "reporting_gap_history", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def verified_pair(self) -> "StoredReportingGap":
        previous, following = self.gap.previous_report, self.gap.next_report
        observed = following.observed_at - previous.observed_at
        received = following.received_at - previous.received_at
        threshold = timedelta(seconds=self.threshold_seconds)
        if (
            int(following.seq) != int(previous.seq) + 1
            or int(following.seq) > MAX_ARCHIVE_SEQ
            or max(observed, received) < threshold
            or self.gap.large_observed_interval != (observed >= threshold)
            or self.gap.large_received_interval != (received >= threshold)
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Stored reporting gap differs from its consecutive archive evidence")
        return self


class ReportingGapCapture(IntervalContract):
    source: UsageArchiveHeadQuery
    source_range_complete: bool
    saved: int = Field(ge=0, le=MAX_SAVED_GAPS)
    already_saved: int = Field(ge=0, le=MAX_SAVED_GAPS)


class OpenReceivedReportingGap(IntervalContract):
    detected_at: AwareDatetime
    threshold_seconds: int = Field(ge=1, le=3600, strict=True)


class ReportingReceiveStatus(IntervalContract):
    state: Literal[
        "not_assessed", "no_open_gap", "receiving_silence", "catching_up", "clock_uncertain"
    ]
    last_received_at: AwareDatetime | None = None
    detected_at: AwareDatetime | None = None
    threshold_seconds: int = Field(default=180, ge=1, le=3600)
    read_at: AwareDatetime

    @model_validator(mode="after")
    def witnessed_silence(self) -> "ReportingReceiveStatus":
        if self.state == "receiving_silence" and (
            self.last_received_at is None
            or self.detected_at is None
            or self.last_received_at + timedelta(seconds=self.threshold_seconds) > self.detected_at
            or self.detected_at > self.read_at
        ):
            raise ValueError("Ongoing reception gap requires its saved detection boundary")
        return self


class ReportingGapScanPosition(IntervalContract):
    source: UsageArchiveHeadQuery
    first_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    last_report: ReportingPoint
    uncertain_clock_pairs: int = Field(ge=0, le=MAX_ARCHIVE_SEQ, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    open_received_gap: OpenReceivedReportingGap | None = None

    @model_serializer(mode="wrap")
    def preserve_original_position(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        values = cast(dict[str, Any], handler(self))
        if self.open_received_gap is None:
            values.pop("open_received_gap", None)
        return values

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "reporting_gap_scan", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def verified_position(self) -> "ReportingGapScanPosition":
        if (
            not self.first_seq <= int(self.last_report.seq) <= MAX_ARCHIVE_SEQ
            or self.uncertain_clock_pairs > int(self.last_report.seq) - self.first_seq
            or self.fingerprint != self.content_fingerprint()
            or (
                self.open_received_gap is not None
                and self.open_received_gap.detected_at
                < self.last_report.received_at
                + timedelta(seconds=self.open_received_gap.threshold_seconds)
            )
        ):
            raise ValueError("Reporting scan position is inconsistent")
        return self


class ReportingGapScan(IntervalContract):
    source: UsageArchiveHeadQuery
    first_seq: int
    through_seq: int | None
    archive_head: int
    state: Literal["caught_up", "more", "missing"]
    missing_seq: int | None
    saved: int
    already_saved: int
    uncertain_clock_pairs: int
    received_silence: bool = False


class ReportingPrefixPosition(IntervalContract):
    source: UsageArchiveHeadQuery
    target_through_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    last_report: ReportingPoint
    uncertain_clock_pairs: int = Field(ge=0, le=MAX_ARCHIVE_SEQ, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "reporting_history_prefix", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def verified_prefix(self) -> "ReportingPrefixPosition":
        if (
            not 1 <= int(self.last_report.seq) <= self.target_through_seq
            or self.uncertain_clock_pairs >= int(self.last_report.seq)
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Historical reporting prefix is inconsistent")
        return self


class ReportingPrefixScan(IntervalContract):
    source: UsageArchiveHeadQuery
    target_through_seq: int
    through_seq: int
    state: Literal["more", "missing", "caught_up"]
    missing_seq: int | None
    saved: int
    already_saved: int
    uncertain_clock_pairs: int
