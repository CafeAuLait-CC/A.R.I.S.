"""Only saved reception facts can request a scoped operational notice."""

import json
from datetime import timedelta
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ, UsageArchiveHeadQuery


class ReportingNotice(IntervalContract):
    kind: Literal["silence", "recovery", "delivery_test"]
    source: UsageArchiveHeadQuery
    occurred_at: AwareDatetime
    source_seq: int | None = Field(default=None, ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    last_received_at: AwareDatetime | None = None
    threshold_seconds: int = Field(default=180, ge=1, le=3600, strict=True)
    previous_seq: int | None = Field(default=None, ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    previous_received_at: AwareDatetime | None = None
    test_id: UUID | None = None

    @model_validator(mode="after")
    def exact_fact(self) -> "ReportingNotice":
        if self.kind == "delivery_test":
            if self.test_id is None or any(
                value is not None
                for value in (
                    self.source_seq,
                    self.last_received_at,
                    self.previous_seq,
                    self.previous_received_at,
                )
            ):
                raise ValueError("Delivery tests cannot claim an observed outage")
        elif self.test_id is not None or self.source_seq is None or self.last_received_at is None:
            raise ValueError("A reception notice requires its saved source boundary")
        elif self.kind == "silence":
            if (
                self.previous_seq is not None
                or self.previous_received_at is not None
                or self.last_received_at + timedelta(seconds=self.threshold_seconds)
                > self.occurred_at
            ):
                raise ValueError("Silence notice requires the saved first detection")
        elif (
            self.previous_seq is None
            or self.previous_received_at is None
            or self.source_seq != self.previous_seq + 1
            or self.last_received_at - self.previous_received_at
            < timedelta(seconds=self.threshold_seconds)
            or self.occurred_at < self.last_received_at
        ):
            raise ValueError("Recovery notice requires the original consecutive received gap")
        return self

    @property
    def event_id(self) -> UUID:
        return reporting_notice_id(
            self.source,
            self.kind,
            self.test_id if self.kind == "delivery_test" else self.source_seq,
        )

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("reporting_notice", canonical_trace(self))


def reporting_notice_id(
    source: UsageArchiveHeadQuery, kind: str, boundary: UUID | int | None
) -> UUID:
    return uuid5(
        NAMESPACE_URL,
        "aris.lyra.reporting.notice/"
        + json.dumps(
            {"kind": kind, "source": source.model_dump(mode="json"), "at": str(boundary)},
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ),
    )
