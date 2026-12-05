"""Exact normal record pairs and retained source anchors; no domain authority here."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from aris.core.contracts import Contract
from aris.core.log_expiry_schemas import LogTarget, digest


class DerivedLogPolicy(Contract):
    primary_type: str
    primary_aggregate: str
    anchor_type: str
    anchor_aggregate: str

    @property
    def types(self) -> tuple[str, str]:
        return self.primary_type, self.anchor_type

    @property
    def fingerprint(self) -> str:
        return digest(self)


class DerivedLogMetadata(Contract):
    record_id: UUID
    node_id: str
    source_count: int = Field(ge=1, strict=True)
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    result_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    candidate_only: Literal[True]


class AcceptedLogMetadata(Contract):
    window_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    node_id: str
    run_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    formal_usage_available: Literal[False]


class DerivedLogFact(Contract):
    target: LogTarget
    metadata: DerivedLogMetadata


class AcceptedLogFact(Contract):
    target: LogTarget
    source_record_id: UUID
    metadata: AcceptedLogMetadata


class DerivedLogGroup(Contract):
    primary: DerivedLogFact
    anchor: AcceptedLogFact
