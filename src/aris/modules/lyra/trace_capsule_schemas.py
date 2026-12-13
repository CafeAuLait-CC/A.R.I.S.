"""Explicit expired-position headers, never a reconstructed empty residency state."""

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.trace_progress_reference import TraceRetirementReference
from aris.modules.lyra.trace_retirement_schemas import TraceRetirement
from aris.modules.lyra.usage_intervals import IntervalContract


class TraceCapsuleHeader(IntervalContract):
    assessment_scope: Literal["retired_trace_capsule_detail", "retired_empty_trace_position"] = (
        "retired_trace_capsule_detail"
    )
    original_position_available: Literal[False] = False
    source: TraceRetirementReference
    closed_receipt_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_canonical_bytes: int = Field(gt=0, le=270336, strict=True)
    detail_retired_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "trace_capsule_header", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def explicit_successor(self) -> "TraceCapsuleHeader":
        if (
            self.detail_retired_at < self.source.retired_at
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 8192
        ):
            raise ValueError("Expired trace capsule header differs from its source")
        return self


def retire_trace_capsule(
    value: TraceRetirement, *, closed_receipt_fingerprint: str, retired_at: datetime
) -> TraceCapsuleHeader:
    from aris.modules.lyra.trace_progress_reference import trace_retirement_reference

    value = TraceRetirement.model_validate(value.model_dump(mode="json"))
    draft = TraceCapsuleHeader.model_construct(
        source=trace_retirement_reference(value),
        closed_receipt_fingerprint=closed_receipt_fingerprint,
        original_canonical_bytes=len(canonical_trace(value).encode()),
        detail_retired_at=retired_at,
        fingerprint="0" * 64,
    )
    return TraceCapsuleHeader.model_validate(
        {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
    )


def retire_empty_trace_position(
    value: TraceRetirement, *, closed_receipt_fingerprint: str, retired_at: datetime
) -> TraceCapsuleHeader:
    value = TraceRetirement.model_validate(value.model_dump(mode="json"))
    p = value.provenance
    if (p.before.residency and p.before.residency.open_runs) or (
        p.position.residency and p.position.residency.open_runs
    ):
        raise ValueError("Nonresident position retirement cannot remove an open user interval")
    named = retire_trace_capsule(
        value, closed_receipt_fingerprint=closed_receipt_fingerprint, retired_at=retired_at
    )
    draft = named.model_copy(
        update={
            "assessment_scope": "retired_empty_trace_position",
            "fingerprint": "0" * 64,
        }
    )
    return TraceCapsuleHeader.model_validate(
        {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
    )
