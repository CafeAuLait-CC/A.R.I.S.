"""A compact bound receipt cannot recreate or authorize deleting the original artifact."""

from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.derivation_schemas import StoredUsageDerivation, UsageDerivationReceipt
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract

MAX_DERIVATION_PROVENANCE_BYTES = 4096


class DerivationProvenance(IntervalContract):
    assessment_scope: Literal["retained_derivation_source"] = "retained_derivation_source"
    original_artifact_available: Literal[False] = False
    retirement_eligibility_assessed: Literal[False] = False
    deletion_enabled: Literal[False] = False
    receipt: UsageDerivationReceipt
    node_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    identity_revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    as_of: AwareDatetime
    first_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    last_seq: int = Field(ge=1, le=9223372036854775807, strict=True)
    last_source_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def id(self) -> UUID:
        return self.receipt.id

    @model_validator(mode="after")
    def bound_source_header(self) -> "DerivationProvenance":
        if (
            self.receipt.duplicate
            or self.receipt.source_count > self.last_seq - self.first_seq + 1
            or not self.last_source_at <= self.as_of <= self.receipt.created_at
            or self.fingerprint != derivation_provenance_fingerprint(self)
            or len(canonical_trace(self).encode()) > MAX_DERIVATION_PROVENANCE_BYTES
        ):
            raise ValueError("Retained derivation source differs from its exact receipt")
        return self


def derivation_provenance_fingerprint(value: DerivationProvenance) -> str:
    return trace_fingerprint(
        "derivation_provenance", canonical_trace(value, exclude={"fingerprint"})
    )


def capture_derivation_provenance(value: StoredUsageDerivation) -> DerivationProvenance:
    # Revalidate the original artifact and its own fingerprints before losing any arrays.
    saved = StoredUsageDerivation.model_validate(value.model_dump(mode="json"))
    request = saved.artifact.request
    values: dict[str, Any] = {
        "receipt": saved.receipt.model_copy(update={"duplicate": False}),
        "node_id": request.sources[0].node_id,
        "agent_id": request.sources[0].agent_id,
        "identity_revision": request.identity_revision,
        "as_of": request.as_of,
        "first_seq": request.sources[0].expected_seq,
        "last_seq": request.sources[-1].expected_seq,
        "last_source_at": max(
            max(source.observed_at, source.received_at, source.compute_observed_at)
            for source in saved.artifact.sources
        ),
    }
    unchecked = DerivationProvenance.model_construct(**values, fingerprint="0" * 64)
    return DerivationProvenance(**values, fingerprint=derivation_provenance_fingerprint(unchecked))
