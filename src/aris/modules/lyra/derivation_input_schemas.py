"""Lossless removal of a request copy already retained inside its derivation result."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract

MAX_INPUT_COPY_BYTES = 8 * 1024 * 1024


class DerivationInputTarget(IntervalContract):
    id: UUID
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    result_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class DeduplicateDerivationInputs(IntervalContract):
    id: UUID
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    targets: tuple[DerivationInputTarget, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def distinct_targets(self) -> "DeduplicateDerivationInputs":
        if len({target.id for target in self.targets}) != len(self.targets):
            raise ValueError("Input deduplication requires distinct original records")
        return self

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("derivation_input_deduplication", canonical_trace(self))


class DerivationInputMaintenanceContext(IntervalContract):
    actor: Literal["system:lyra-maintenance"] = "system:lyra-maintenance"
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")


class DerivationInputReceipt(IntervalContract):
    id: UUID
    node_id: str
    inputs_deduplicated: int = Field(ge=0, le=128, strict=True)
    bytes_removed: int = Field(ge=0, le=MAX_INPUT_COPY_BYTES, strict=True)
    duplicate: bool = Field(strict=True)
