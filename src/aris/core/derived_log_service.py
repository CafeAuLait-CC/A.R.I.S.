"""Core expires only normal primary pairs; original accepted source anchors remain."""

import hashlib
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid5

from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.derived_log_repo import DerivedLogRepository
from aris.core.derived_log_schemas import (
    AcceptedLogFact,
    AcceptedLogMetadata,
    DerivedLogFact,
    DerivedLogGroup,
    DerivedLogMetadata,
    DerivedLogPolicy,
)
from aris.core.log_expiry_repo import LogExpiryRepository, event_snapshot
from aris.core.log_expiry_schemas import LogTarget, digest
from aris.core.progress_log_repo import audit_snapshot
from aris.core.progress_log_schemas import ProgressAuditSnapshot, ProgressLogScope
from aris.core.relay.schemas import EventEnvelope, EventSelector

ACTION = "core.history.derived_logs_retired"
COMPLETE = "core.history.derived_scope_completed"
FAILED = "core.history.derived_scope_failed"


def normal_facts(
    scope: ProgressLogScope,
    policy: DerivedLogPolicy,
    events: list[EventEnvelope],
    audits: list[ProgressAuditSnapshot],
) -> tuple[tuple[DerivedLogFact, ...], tuple[AcceptedLogFact, ...]]:
    by_audit: dict[tuple[str, str, str, str], list[ProgressAuditSnapshot]] = defaultdict(list)
    for a in audits:
        by_audit[(a.actor, a.action, a.target, a.request_id)].append(a)
    primary, anchors = [], []
    seen: dict[tuple[str, str], int] = defaultdict(int)
    for e in events:
        seen[(e.event_type, e.aggregate_id)] += 1
    for e in events:
        try:
            if (
                e.event_version != 1
                or e.aggregate_version != 1
                or seen[(e.event_type, e.aggregate_id)] != 1
                or max(e.occurred_at, e.recorded_at) >= scope.before
            ):
                continue
            matches = by_audit[(e.actor, e.event_type, e.aggregate_id, e.correlation_id)]
            if len(matches) != 1:
                continue
            a = matches[0]
            if a.recorded_at != e.recorded_at or a.recorded_at >= scope.before:
                continue
            target = LogTarget(
                event_id=e.event_id,
                event_fingerprint=digest(e),
                audit_id=a.id,
                audit_fingerprint=digest(a),
            )
            if e.event_type == policy.primary_type:
                data = DerivedLogMetadata.model_validate(e.payload)
                expected = data.model_dump(mode="json", exclude={"record_id", "node_id"})
                if (
                    e.aggregate_type == policy.primary_aggregate
                    and e.aggregate_id == str(data.record_id)
                    and e.causation_id == data.record_id
                    and data.node_id == scope.aggregate_id
                    and a.changes == expected
                ):
                    primary.append(DerivedLogFact(target=target, metadata=data))
            elif e.event_type == policy.anchor_type:
                anchor = AcceptedLogMetadata.model_validate(e.payload)
                if (
                    e.aggregate_type == policy.anchor_aggregate
                    and e.aggregate_id == anchor.window_key
                    and anchor.node_id == scope.aggregate_id
                    and a.changes == e.payload
                ):
                    anchors.append(
                        AcceptedLogFact(
                            target=target, source_record_id=e.causation_id, metadata=anchor
                        )
                    )
        except (ValueError, TypeError, KeyError):
            continue
    return tuple(primary), tuple(anchors)


class DerivedLogMaintenance:
    def __init__(
        self, policy: DerivedLogPolicy, subscribers: Callable[[], tuple[EventSelector, ...]]
    ) -> None:
        self.policy, self.subscribers = policy, subscribers

    def _policy(self, scope: ProgressLogScope) -> None:
        if scope.policy_fingerprint != self.policy.fingerprint:
            raise DomainError("CONFLICT", "Derived log policy differs", 409)

    def completed(self, db: Session, scope: ProgressLogScope) -> bool:
        self._policy(scope)
        row = db.get(AuditEntry, str(uuid5(scope.id, "complete")), populate_existing=True)
        if row is None:
            return False
        if row.action != COMPLETE or row.changes.get("scope_fingerprint") != scope.fingerprint:
            raise DomainError("CONFLICT", "Derived completion differs", 409)
        return True

    def candidates(
        self, db: Session, scope: ProgressLogScope
    ) -> tuple[tuple[DerivedLogFact, ...], tuple[AcceptedLogFact, ...]]:
        self._policy(scope)
        return normal_facts(
            scope, self.policy, *DerivedLogRepository(db).inventory(scope, self.policy)
        )

    def removable_groups(
        self, db: Session, groups: tuple[DerivedLogGroup, ...]
    ) -> tuple[DerivedLogGroup, ...]:
        if not groups or any(
            s.event_version == 1 and s.event_type in self.policy.types for s in self.subscribers()
        ):
            return ()
        removable = DerivedLogRepository(db).removable(
            tuple(str(g.primary.target.event_id) for g in groups),
            tuple(str(g.anchor.target.event_id) for g in groups),
        )
        return tuple(g for g in groups if str(g.primary.target.event_id) in removable)

    def expire(
        self, db: Session, scope: ProgressLogScope, groups: tuple[DerivedLogGroup, ...]
    ) -> int:
        self._policy(scope)
        if not 1 <= len(groups) <= 64:
            raise ValueError("Derived log expiry requires one to64 normal pairs")
        groups = tuple(DerivedLogGroup.model_validate(g.model_dump()) for g in groups)
        target_fp = hashlib.sha256(
            (scope.fingerprint + ":" + ",".join(digest(g) for g in groups)).encode()
        ).hexdigest()
        id = uuid5(scope.id, target_fp)
        primary_ids = tuple(str(g.primary.target.event_id) for g in groups)
        primary_audits = tuple(str(g.primary.target.audit_id) for g in groups)
        targets = tuple(t for g in groups for t in (g.primary.target, g.anchor.target))
        if len({t.event_id for t in targets}) != len(targets) or len(
            {t.audit_id for t in targets}
        ) != len(targets):
            raise DomainError("CONFLICT", "Derived source references overlap", 409)
        repo = LogExpiryRepository(db)
        old = db.get(AuditEntry, str(id), populate_existing=True)
        if old is not None:
            if (
                old.action != ACTION
                or old.changes.get("target_fingerprint") != target_fp
                or repo.remaining(primary_ids, primary_audits)
            ):
                raise DomainError("CONFLICT", "Derived batch receipt differs", 409)
            return 0
        if self.removable_groups(db, groups) != groups:
            raise DomainError(
                "CONFLICT", "Derived logs are published, referenced or subscribed", 409
            )
        outbox, events, audits = repo.locked(
            tuple(str(t.event_id) for t in targets), tuple(str(t.audit_id) for t in targets)
        )
        # A peer may have committed while this transaction waited for Outbox.
        old = db.get(AuditEntry, str(id), populate_existing=True)
        if old is not None:
            if (
                old.action != ACTION
                or old.changes.get("target_fingerprint") != target_fp
                or repo.remaining(primary_ids, primary_audits)
            ):
                raise DomainError("CONFLICT", "Derived peer receipt differs", 409)
            return 0
        fresh = normal_facts(
            scope,
            self.policy,
            [event_snapshot(e) for e in events],
            [audit_snapshot(a) for a in audits],
        )
        if (
            len(outbox) != len(targets)
            or sorted(fresh[0], key=lambda f: str(f.target.event_id))
            != sorted((g.primary for g in groups), key=lambda f: str(f.target.event_id))
            or sorted(fresh[1], key=lambda f: str(f.target.event_id))
            != sorted((g.anchor for g in groups), key=lambda f: str(f.target.event_id))
            or self.removable_groups(db, groups) != groups
        ):
            raise DomainError(
                "CONFLICT", "Original derived log pair or retained source changed", 409
            )
        repo.delete(primary_ids, primary_audits)
        db.add(
            AuditEntry(
                id=str(id),
                actor="core-derived-log-maintenance",
                action=ACTION,
                target=str(scope.id),
                request_id=str(scope.id),
                recorded_at=datetime.now(UTC),
                changes={
                    "scope_fingerprint": scope.fingerprint,
                    "source_evidence_fingerprint": scope.source_evidence_fingerprint,
                    "target_fingerprint": target_fp,
                    "groups": len(groups),
                    "events": len(groups),
                    "audits": len(groups),
                    "outboxes": len(groups),
                },
            )
        )
        db.flush()
        return len(groups)

    def complete(self, db: Session, scope: ProgressLogScope) -> None:
        if not self.completed(db, scope):
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "complete")),
                    actor="core-derived-log-maintenance",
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
        rows = [db.get(AuditEntry, str(uuid5(scope.id, "failure:" + str(i)))) for i in range(1, 4)]
        if any(
            r is not None
            and (r.action != FAILED or r.changes.get("scope_fingerprint") != scope.fingerprint)
            for r in rows
        ):
            raise DomainError("CONFLICT", "Derived failure receipt differs", 409)
        return sum(r is not None for r in rows)

    def record_failure(self, db: Session, scope: ProgressLogScope, code: str) -> int:
        count = self.failure_count(db, scope)
        if count < 3:
            count += 1
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "failure:" + str(count))),
                    actor="core-derived-log-maintenance",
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
