"""A small link to an existing original success, never new recording evidence."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class AcceptanceRetirement(IntervalContract):
    assessment_scope: Literal["retired_stable_acceptance"] = "retired_stable_acceptance"
    key: str = Field(pattern=r"^[a-f0-9]{64}$")
    layout_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    work_id: UUID
    derivation_id: UUID
    derivation_retirement_id: UUID
    derivation_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    retired_at: AwareDatetime
    original_canonical_bytes: int = Field(ge=1, le=4194304, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def id(self) -> UUID:
        return uuid5(self.work_id, "acceptance/" + self.key)

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "acceptance_retirement", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def checked_fingerprint(self) -> "AcceptanceRetirement":
        if (
            self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 2048
        ):
            raise ValueError("Retired acceptance differs from its original receipt link")
        return self


def acceptance_tombstone(value: AcceptanceRetirement) -> str:
    return canonical_trace(
        AcceptanceTombstone(
            key=value.key,
            retirement_id=value.id,
            derivation_retirement_fingerprint=value.derivation_retirement_fingerprint,
        )
    )


class AcceptanceTombstone(IntervalContract):
    assessment_scope: Literal["retired_stable_acceptance"] = "retired_stable_acceptance"
    key: str = Field(pattern=r"^[a-f0-9]{64}$")
    retirement_id: UUID
    derivation_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
