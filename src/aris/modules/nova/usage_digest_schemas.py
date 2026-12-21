"""Small saved-report references and private-recipient summaries, never raw usage."""

import hashlib
import json
from datetime import date, timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from aris.core.access.schemas import AccessContract
from aris.modules.lyra.sampling_coverage import NodeSamplingCoverage

_NAMESPACE = UUID("a6b864fb-742f-4b3b-bda7-4cc25a52b68b")


class WeeklyDigestSelection(AccessContract):
    source: Literal["window", "daily_rollups"]
    id: UUID
    node_id: str = Field(min_length=1, max_length=128)
    week: date = Field(le=date.max - timedelta(days=7))
    timezone: str = Field(min_length=1, max_length=64)
    mode: Literal["mine", "node"] = "mine"
    recipient_user_id: UUID
    channel_id: str | None = Field(default=None, pattern=r"^[CG][A-Z0-9]{1,127}$")

    @model_serializer(mode="wrap")
    def preserve_private_selection(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        values = cast(dict[str, Any], handler(self))
        if self.channel_id is None:
            values.pop("channel_id", None)
        return values

    @model_validator(mode="after")
    def channel_is_aggregate(self) -> "WeeklyDigestSelection":
        if self.channel_id is not None and self.mode != "node":
            raise ValueError("Channel digests require aggregate node usage")
        return self

    @field_validator("week")
    @classmethod
    def monday(cls, value: date) -> date:
        if value.weekday() != 0:
            raise ValueError("Select a Monday")
        return value

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Select an IANA timezone") from None
        return value

    @property
    def event_id(self) -> UUID:
        return uuid5(
            _NAMESPACE,
            f"weekly:{self.source}:{self.id}:{self.recipient_user_id}:{self.mode}"
            + (f":channel:{self.channel_id}" if self.channel_id is not None else ""),
        )


class WeeklyDigestGroup(AccessContract):
    """One deterministic delivery within a single recipient and calendar week."""

    sources: tuple[WeeklyDigestSelection, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def same_scope(self) -> "WeeklyDigestGroup":
        first = self.sources[0]
        if len(self.sources) > 1 and first.source != "daily_rollups":
            raise ValueError("Only published daily rollups can be combined")
        if [s.node_id for s in self.sources] != sorted({s.node_id for s in self.sources}) or len(
            {s.id for s in self.sources}
        ) != len(self.sources):
            raise ValueError("Weekly reports require distinct nodes in canonical order")
        for item in self.sources[1:]:
            if item != first.model_copy(update={"node_id": item.node_id, "id": item.id}):
                raise ValueError("Weekly reports differ in period or recipient scope")
        return self

    @property
    def event_id(self) -> UUID:
        if len(self.sources) == 1:
            return self.sources[0].event_id
        return uuid5(_NAMESPACE, "combined:" + ",".join(str(s.event_id) for s in self.sources))


class WeeklyDigestSummary(AccessContract):
    sampling_coverage: NodeSamplingCoverage | None = None
    selection: WeeklyDigestSelection
    saved_at: AwareDatetime
    coverage: Literal["complete", "partial", "unknown"]
    verified_usage_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    verified_gap_microseconds: int | None = Field(default=None, ge=0)
    verified_session_microseconds: int | None = Field(default=None, ge=0)

    @model_serializer(mode="wrap")
    def preserve_legacy_summary(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        values = cast(dict[str, Any], handler(self))
        if self.sampling_coverage is None:
            values.pop("sampling_coverage", None)
        return values

    @model_validator(mode="after")
    def honest_totals(self) -> "WeeklyDigestSummary":
        sampling = self.sampling_coverage
        if sampling is not None:
            missing = sampling.unverified_gpu_microseconds + sampling.uncovered_gpu_microseconds
            if (
                (self.coverage == "complete" and missing != 0)
                or (
                    self.coverage == "partial"
                    and (missing == 0 or sampling.confirmed_gpu_microseconds == 0)
                )
                or (self.coverage == "unknown" and sampling.confirmed_gpu_microseconds != 0)
            ):
                raise ValueError("Sampling totals differ from saved coverage")
        if self.total_usage_microseconds != (
            self.verified_usage_microseconds if self.coverage == "complete" else None
        ) or self.verified_session_microseconds != (
            self.verified_usage_microseconds + self.verified_gap_microseconds
            if self.verified_gap_microseconds is not None
            else None
        ):
            raise ValueError("Weekly digest totals differ from their saved coverage")
        return self

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(b"aris.saved_weekly_digest\x00" + encoded.encode()).hexdigest()


class EnqueueWeeklyDigest(AccessContract):
    selection: WeeklyDigestSelection
    expected_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
