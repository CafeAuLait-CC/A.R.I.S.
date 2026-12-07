"""Expire one bounded original log group only after its caller proves full closure."""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid5

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import ChildLogFact
from aris.core.child_log_service import original_pairs
from aris.core.contracts import Contract, DomainError
from aris.core.derived_log_repo import ClosedLogRepository
from aris.core.log_expiry_repo import LogExpiryRepository, event_snapshot
from aris.core.log_expiry_schemas import digest
from aris.core.progress_log_repo import audit_snapshot
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.relay.schemas import EventSelector

ACTION = "core.history.closed_group_logs_retired"
COMPLETE = "core.history.closed_group_scope_completed"
FAILED = "core.history.closed_group_scope_failed"


class ClosedLogPolicy(Contract):
    event_types: tuple[str, ...] = Field(min_length=1, max_length=8)
    exception_types: tuple[str, ...] = Field(default=(), max_length=4)
    dependent_types: tuple[str, ...] = Field(default=(), max_length=4)
    context_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def fingerprint(self) -> str:
        return digest(self)

    @model_validator(mode="after")
    def distinct(self) -> "ClosedLogPolicy":
        types = (*self.event_types, *self.exception_types, *self.dependent_types)
        if len(set(types)) != len(types) or any(not t for t in types):
            raise ValueError("Closed log policy requires distinct explicit families")
        return self


class ClosedLogGroup(Contract):
    key: str = Field(min_length=1, max_length=128)
    facts: tuple[ChildLogFact, ...] = Field(min_length=1, max_length=4096)
    dependent_aggregate_ids: tuple[str, ...] = Field(min_length=1, max_length=4096)

    @property
    def fingerprint(self) -> str:
        return digest(self)

    @model_validator(mode="after")
    def distinct(self) -> "ClosedLogGroup":
        if len({f.event.event_id for f in self.facts}) != len(self.facts) or len(
            {f.audit.id for f in self.facts}
        ) != len(self.facts):
            raise ValueError("Closed group must contain distinct original pairs")
        return self


class ClosedLogMaintenance:
    def __init__(
        self, policy: ClosedLogPolicy, subscribers: Callable[[], tuple[EventSelector, ...]]
    ) -> None:
        self.policy, self.subscribers = policy, subscribers

    def _policy(self, scope: ProgressLogScope) -> None:
        if scope.policy_fingerprint != self.policy.fingerprint:
            raise DomainError("CONFLICT", "Closed group policy differs", 409)

    def removable(self, db: Session, group: ClosedLogGroup) -> bool:
        repo = ClosedLogRepository(db)
        if self.policy.dependent_types:
            events, audits = repo.inventory(
                self.policy.dependent_types, group.dependent_aggregate_ids
            )
            if events or audits:
                return False
        return repo.unreferenced(tuple(str(f.event.event_id) for f in group.facts))

    def expire(self, db: Session, scope: ProgressLogScope, group: ClosedLogGroup) -> int:
        group = ClosedLogGroup.model_validate(group.model_dump())
        if scope.policy_fingerprint != self.policy.fingerprint or any(
            f.event.event_type not in self.policy.event_types
            or max(f.event.occurred_at, f.event.recorded_at, f.audit.recorded_at) >= scope.before
            for f in group.facts
        ):
            raise DomainError("CONFLICT", "Closed group policy or original cutoff differs", 409)
        if any(
            s.event_version == 1 and s.event_type in self.policy.event_types
            for s in self.subscribers()
        ):
            raise DomainError("CONFLICT", "Closed group has an active subscriber", 409)
        operation = uuid5(scope.id, group.fingerprint)
        ids = tuple(str(f.event.event_id) for f in group.facts)
        audit_ids = tuple(str(f.audit.id) for f in group.facts)
        repo = LogExpiryRepository(db)
        previous = db.get(AuditEntry, str(operation), populate_existing=True)
        if previous is not None:
            if (
                previous.actor != "core-closed-group-maintenance"
                or previous.action != ACTION
                or previous.target != str(scope.id)
                or previous.request_id != str(scope.id)
                or previous.changes.get("scope_fingerprint") != scope.fingerprint
                or previous.changes.get("source_evidence_fingerprint")
                != scope.source_evidence_fingerprint
                or previous.changes.get("target_fingerprint") != group.fingerprint
                or repo.remaining(ids, audit_ids)
            ):
                raise DomainError("CONFLICT", "Closed group receipt differs", 409)
            return 0
        guard = ClosedLogRepository(db)
        if not self.removable(db, group):
            raise DomainError("CONFLICT", "Closed group remains published or referenced", 409)
        outbox, events, audits = repo.locked(ids, audit_ids)
        # Another caller may have finished while we waited for the Outbox lock.
        previous = db.get(AuditEntry, str(operation), populate_existing=True)
        if previous is not None:
            return self.expire(db, scope, group)
        current = tuple(
            sorted(
                (str(f.event.event_id), digest(f.target))
                for f in original_pairs(
                    [event_snapshot(e) for e in events], [audit_snapshot(a) for a in audits]
                )[0]
            )
        )
        expected = tuple(sorted((str(f.event.event_id), digest(f.target)) for f in group.facts))
        aggregate_ids = tuple(sorted({f.event.aggregate_id for f in group.facts}))
        inventory, rejected = original_pairs(
            *guard.inventory(
                (*self.policy.event_types, *self.policy.exception_types), aggregate_ids
            )
        )
        if (
            len(outbox) != len(ids)
            or len(events) != len(ids)
            or len(audits) != len(ids)
            or current != expected
            or rejected
            or tuple(sorted((str(f.event.event_id), digest(f.target)) for f in inventory))
            != expected
            or not self.removable(db, group)
        ):
            raise DomainError("CONFLICT", "Original closed group or references changed", 409)
        repo.delete(ids, audit_ids)
        db.add(
            AuditEntry(
                id=str(operation),
                actor="core-closed-group-maintenance",
                action=ACTION,
                target=str(scope.id),
                request_id=str(scope.id),
                recorded_at=datetime.now(UTC),
                changes={
                    "scope_fingerprint": scope.fingerprint,
                    "source_evidence_fingerprint": scope.source_evidence_fingerprint,
                    "target_fingerprint": group.fingerprint,
                    "events": len(ids),
                    "audits": len(ids),
                    "outboxes": len(ids),
                },
            )
        )
        db.flush()
        return len(ids)

    def completed(self, db: Session, scope: ProgressLogScope) -> bool:
        self._policy(scope)
        row = db.get(AuditEntry, str(uuid5(scope.id, "complete")), populate_existing=True)
        if row is None:
            return False
        if (
            row.actor != "core-closed-group-maintenance"
            or row.target != str(scope.id)
            or row.request_id != str(scope.id)
            or row.action != COMPLETE
            or row.changes.get("scope_fingerprint") != scope.fingerprint
        ):
            raise DomainError("CONFLICT", "Closed group completion differs", 409)
        return True

    def complete(self, db: Session, scope: ProgressLogScope) -> None:
        if not self.completed(db, scope):
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "complete")),
                    actor="core-closed-group-maintenance",
                    action=COMPLETE,
                    target=str(scope.id),
                    request_id=str(scope.id),
                    recorded_at=datetime.now(UTC),
                    changes={
                        "scope_fingerprint": scope.fingerprint,
                        "source_evidence_fingerprint": scope.source_evidence_fingerprint,
                    },
                )
            )
            db.flush()

    def failure_count(self, db: Session, scope: ProgressLogScope) -> int:
        self._policy(scope)
        rows = [db.get(AuditEntry, str(uuid5(scope.id, "failure:" + str(i)))) for i in range(1, 4)]
        if any(
            r is not None
            and (
                r.actor != "core-closed-group-maintenance"
                or r.target != str(scope.id)
                or r.request_id != str(scope.id)
                or r.action != FAILED
                or r.changes.get("scope_fingerprint") != scope.fingerprint
            )
            for r in rows
        ):
            raise DomainError("CONFLICT", "Closed group failure receipt differs", 409)
        return sum(r is not None for r in rows)

    def record_failure(self, db: Session, scope: ProgressLogScope, code: str) -> int:
        count = self.failure_count(db, scope)
        if count < 3:
            count += 1
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "failure:" + str(count))),
                    actor="core-closed-group-maintenance",
                    action=FAILED,
                    target=str(scope.id),
                    request_id=str(scope.id),
                    recorded_at=datetime.now(UTC),
                    changes={
                        "scope_fingerprint": scope.fingerprint,
                        "attempt": count,
                        "code": code,
                    },
                )
            )
            db.flush()
        return count
