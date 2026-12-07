"""Original normal pairs with retained parent facts; concrete meanings belong to callers."""

import hashlib

from pydantic import Field, model_validator

from aris.core.contracts import Contract
from aris.core.log_expiry_schemas import LogTarget, digest
from aris.core.progress_log_schemas import ProgressAuditSnapshot
from aris.core.relay.schemas import EventEnvelope


class ChildLogPolicy(Contract):
    primary_type: str
    context_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    parent_types: tuple[str, ...] = Field(min_length=1, max_length=4)
    anchor_type: str | None = Field(default=None, exclude_if=lambda v: v is None)
    exception_types: tuple[str, ...] = Field(default=(), max_length=4)
    version_receipts: bool = Field(default=True, strict=True, exclude_if=lambda v: v is True)

    @property
    def types(self) -> tuple[str, ...]:
        return (
            self.primary_type,
            *self.parent_types,
            *((self.anchor_type,) if self.anchor_type else ()),
            *self.exception_types,
        )

    @property
    def fingerprint(self) -> str:
        return digest(self)

    @model_validator(mode="after")
    def distinct(self) -> "ChildLogPolicy":
        if len(set(self.types)) != len(self.types) or any(not t for t in self.types):
            raise ValueError("Normal child policy requires distinct explicit families")
        return self


class ChildLogFact(Contract):
    event: EventEnvelope
    audit: ProgressAuditSnapshot

    @property
    def target(self) -> LogTarget:
        return LogTarget(
            event_id=self.event.event_id,
            event_fingerprint=digest(self.event),
            audit_id=self.audit.id,
            audit_fingerprint=digest(self.audit),
        )

    @model_validator(mode="after")
    def exact_original_pair(self) -> "ChildLogFact":
        e, a = self.event, self.audit
        if (
            e.event_version != 1
            or e.aggregate_version < 1
            or (a.actor, a.action, a.target, a.request_id, a.recorded_at, a.changes)
            != (e.actor, e.event_type, e.aggregate_id, e.correlation_id, e.recorded_at, e.payload)
        ):
            raise ValueError("Normal child fact differs from its unique original audit")
        return self


class ChildLogGroup(Contract):
    primary: ChildLogFact
    parents: tuple[ChildLogFact, ...] = Field(min_length=1, max_length=8192)

    @staticmethod
    def fingerprint_parents(parents: tuple[ChildLogFact, ...]) -> str:
        return hashlib.sha256(
            ",".join(
                digest(f.target) for f in sorted(parents, key=lambda p: str(p.event.event_id))
            ).encode()
        ).hexdigest()

    @property
    def parent_fingerprint(self) -> str:
        return self.fingerprint_parents(self.parents)

    @model_validator(mode="after")
    def distinct(self) -> "ChildLogGroup":
        facts = (self.primary, *self.parents)
        if len({f.event.event_id for f in facts}) != len(facts) or len(
            {f.audit.id for f in facts}
        ) != len(facts):
            raise ValueError("Normal child and parent facts must be distinct original pairs")
        return self


class ChildLogVersionRange(Contract):
    aggregate_id: str = Field(min_length=1, max_length=128)
    first_version: int = Field(ge=1, strict=True)
    last_version: int = Field(ge=1, strict=True)
    parent_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def ordered(self) -> "ChildLogVersionRange":
        if self.last_version < self.first_version:
            raise ValueError("Retired normal versions must form a nonempty interval")
        return self
