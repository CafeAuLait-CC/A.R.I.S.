"""Bounded diagnostic pages contain exact original byte counts, never deletion authority."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.modules.lyra.ledger_operation_provenance import LedgerOperationReuse
from aris.modules.lyra.usage_intervals import IntervalContract


class LedgerReuseCursor(IntervalContract):
    as_of: AwareDatetime
    derivation_id: UUID

    @field_validator("as_of")
    @classmethod
    def utc_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class InspectLedgerOperationReuse(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    limit: int = Field(default=16, ge=1, le=16, strict=True)
    after: LedgerReuseCursor | None = None


class LedgerOperationReusePage(IntervalContract):
    assessment_scope: Literal["ledger_operation_receipt_reuse_page"] = (
        "ledger_operation_receipt_reuse_page"
    )
    read_only: Literal[True] = True
    deletion_enabled: Literal[False] = False
    query: InspectLedgerOperationReuse
    read_at: AwareDatetime
    operations: tuple[LedgerOperationReuse, ...] = Field(max_length=16)
    original_body_bytes: int = Field(ge=0, le=262144, strict=True)
    next: LedgerReuseCursor | None = None

    @model_validator(mode="after")
    def exact_page(self) -> "LedgerOperationReusePage":
        if (
            len(self.operations) > self.query.limit
            or len({item.operation_id for item in self.operations}) != len(self.operations)
            or self.original_body_bytes
            != sum(
                item.original_request_bytes + item.original_result_bytes for item in self.operations
            )
            or (self.next is not None and len(self.operations) != self.query.limit)
        ):
            raise ValueError("Ledger reuse page differs from its verified operations")
        return self
