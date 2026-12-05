"""Trusted generic progress-log groups; concrete event names come from composition."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from aris.core.contracts import Contract
from aris.core.log_expiry_schemas import LogTarget, digest


class ProgressLogPolicy(Contract):
    primary_type: str
    primary_aggregate: str
    job_aggregate: str
    queued_type: str
    claimed_type: str
    completed_type: str

    @property
    def fingerprint(self) -> str:
        return digest(self)

    @property
    def types(self) -> tuple[str, ...]:
        return (self.primary_type, self.queued_type, self.claimed_type, self.completed_type)

    @model_validator(mode="after")
    def distinct(self) -> "ProgressLogPolicy":
        if len(set(self.types)) != 4 or any(not v for v in self.types):
            raise ValueError("Progress policy requires four distinct explicit event types")
        return self


class ProgressLogScope(Contract):
    id: UUID
    policy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    aggregate_id: str = Field(min_length=1, max_length=128)
    through_version: int = Field(ge=1, strict=True)
    before: AwareDatetime
    source_evidence_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def fingerprint(self) -> str:
        return digest(self)


class ProgressAuditSnapshot(Contract):
    id: UUID
    actor: str
    action: str
    target: str
    request_id: str
    recorded_at: AwareDatetime
    changes: dict[str, JsonValue]


class ProgressLogGroup(Contract):
    primary_event_id: UUID
    entry_id: UUID
    primary_version: int = Field(ge=1)
    job_id: UUID
    targets: tuple[LogTarget, ...] = Field(min_length=4, max_length=4)

    @model_validator(mode="after")
    def distinct(self) -> "ProgressLogGroup":
        if (
            len({t.event_id for t in self.targets}) != 4
            or len({t.audit_id for t in self.targets}) != 4
        ):
            raise ValueError("Progress groups require four unique exact pairs")
        return self


class PrimaryProgressMetadata(Contract):
    entry_id: UUID
    node_id: str
    revision: int = Field(ge=1, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    quota_usage_available: Literal[False]


class JobProgressMetadata(Contract):
    job_id: UUID
    state: Literal["queued", "running", "completed"]
    version: int = Field(ge=1, strict=True)
    attempts: int = Field(ge=0, strict=True)
    code: None
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    recording_fingerprint: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    quota_usage_available: Literal[False]
