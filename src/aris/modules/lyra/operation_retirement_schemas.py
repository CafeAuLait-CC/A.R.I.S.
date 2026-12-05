"""A small link to an already retained original success; no new measurement evidence."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.ledger_schemas import canonical_ledger, ledger_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class LedgerOperationRetirement(IntervalContract):
    assessment_scope: Literal["retired_ledger_operation"] = "retired_ledger_operation"
    operation_id: UUID
    work_id: UUID
    derivation_id: UUID
    derivation_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    retired_at: AwareDatetime
    original_request_bytes: int = Field(ge=1, le=65536, strict=True)
    original_result_bytes: int = Field(ge=1, le=65536, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return ledger_fingerprint(
            "operation_retirement", canonical_ledger(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_link(self) -> "LedgerOperationRetirement":
        if self.fingerprint != self.content_fingerprint():
            raise ValueError("Retired operation differs from its exact original-success link")
        return self


class LedgerOperationTombstone(IntervalContract):
    assessment_scope: Literal["retired_ledger_operation"] = "retired_ledger_operation"
    operation_id: UUID
    retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def operation_tombstone(value: LedgerOperationRetirement) -> str:
    return canonical_ledger(
        LedgerOperationTombstone(
            operation_id=value.operation_id, retirement_fingerprint=value.fingerprint
        )
    )


def operation_removed_body_bytes(value: LedgerOperationRetirement) -> int:
    # Include both the original row's marker and the new receipt's marker column.
    # Scalar/FK/index overhead and eventual physical vacuum are not measured here.
    return (
        value.original_request_bytes
        + value.original_result_bytes
        - 4
        - 2 * len(operation_tombstone(value).encode())
    )
