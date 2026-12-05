"""Expire exact normal groups through the existing Core lock/delete boundary."""

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.log_expiry_repo import LogExpiryRepository, event_snapshot
from aris.core.log_expiry_schemas import LogTarget, digest
from aris.core.progress_log_repo import ProgressLogRepository, audit_snapshot
from aris.core.progress_log_schemas import (
    JobProgressMetadata,
    PrimaryProgressMetadata,
    ProgressAuditSnapshot,
    ProgressLogGroup,
    ProgressLogPolicy,
    ProgressLogScope,
)
from aris.core.relay.schemas import EventEnvelope, EventSelector
from aris.core.relay.service import has_event_publications_in_transaction

ACTION = "core.history.progress_logs_retired"
COMPLETE = "core.history.progress_scope_completed"


def receipt_id(scope: ProgressLogScope) -> UUID:
    return uuid5(NAMESPACE_URL, "aris.core.progress.complete:" + scope.fingerprint)


def grouped(
    scope: ProgressLogScope,
    policy: ProgressLogPolicy,
    events: list[EventEnvelope],
    audits: list[ProgressAuditSnapshot],
) -> tuple[ProgressLogGroup, ...]:
    by_job: dict[str, list[EventEnvelope]] = defaultdict(list)
    by_audit: dict[tuple[str, str, str, str], list[ProgressAuditSnapshot]] = defaultdict(list)
    for e in events:
        if e.aggregate_type == policy.job_aggregate:
            by_job[e.aggregate_id].append(e)
    for a in audits:
        by_audit[(a.actor, a.action, a.target, a.request_id)].append(a)
    result = []
    for e in events:
        if e.event_type != policy.primary_type:
            continue
        try:
            payload = e.payload
            PrimaryProgressMetadata.model_validate(payload)
            if (
                e.event_version != 1
                or e.aggregate_type != policy.primary_aggregate
                or e.aggregate_id != scope.aggregate_id
                or not 1 <= e.aggregate_version <= scope.through_version
                or payload.get("node_id") != scope.aggregate_id
                or payload.get("revision") != e.aggregate_version
                or not isinstance(payload.get("fingerprint"), str)
                or re.fullmatch(r"[a-f0-9]{64}", str(payload["fingerprint"])) is None
            ):
                continue
            entry = UUID(str(payload["entry_id"]))
            primary_audits = [
                a
                for a in by_audit[(e.actor, e.event_type, str(entry), e.correlation_id)]
                if a.recorded_at == e.recorded_at
                and a.changes
                == {
                    "node_id": scope.aggregate_id,
                    "revision": e.aggregate_version,
                    "fingerprint": payload["fingerprint"],
                    "operation_id": str(e.causation_id),
                }
            ]
            jobs = sorted(
                by_job[str(e.causation_id)],
                key=lambda j: (
                    policy.types.index(j.event_type) if j.event_type in policy.types else 99,
                    str(j.event_id),
                ),
            )
            if (
                len(primary_audits) != 1
                or len(jobs) != 3
                or {j.event_type for j in jobs} != set(policy.types[1:])
            ):
                continue
            pairs = [(e, primary_audits[0])]
            for j in jobs:
                state, attempts = (
                    ("queued", 0)
                    if j.event_type == policy.queued_type
                    else ("running", 1)
                    if j.event_type == policy.claimed_type
                    else ("completed", 1)
                )
                data = j.payload
                JobProgressMetadata.model_validate(data)
                if (
                    j.event_version != 1
                    or j.aggregate_id != str(e.causation_id)
                    or data.get("job_id") != j.aggregate_id
                    or type(data.get("version")) is not int
                    or data.get("version") != j.aggregate_version
                    or data.get("state") != state
                    or type(data.get("attempts")) is not int
                    or data.get("attempts") != attempts
                    or data.get("code") is not None
                    or (
                        state == "completed"
                        and (
                            not isinstance(data.get("recording_fingerprint"), str)
                            or re.fullmatch(r"[a-f0-9]{64}", str(data["recording_fingerprint"]))
                            is None
                        )
                    )
                ):
                    break
                matches = [
                    a
                    for a in by_audit[(j.actor, j.event_type, j.aggregate_id, j.correlation_id)]
                    if a.recorded_at == j.recorded_at and a.changes == data
                ]
                if len(matches) != 1:
                    break
                pairs.append((j, matches[0]))
            if len({j.payload.get("request_fingerprint") for j in jobs}) != 1:
                continue
            if len(jobs) == 3 and not (
                jobs[0].aggregate_version < jobs[1].aggregate_version < jobs[2].aggregate_version
            ):
                continue
            if len(pairs) != 4 or any(
                max(v.occurred_at, v.recorded_at, a.recorded_at) >= scope.before for v, a in pairs
            ):
                continue
            result.append(
                ProgressLogGroup(
                    primary_event_id=e.event_id,
                    entry_id=entry,
                    primary_version=e.aggregate_version,
                    job_id=e.causation_id,
                    targets=tuple(
                        LogTarget(
                            event_id=v.event_id,
                            event_fingerprint=digest(v),
                            audit_id=a.id,
                            audit_fingerprint=digest(a),
                        )
                        for v, a in pairs
                    ),
                )
            )
        except (KeyError, ValueError, TypeError):
            continue
    return tuple(sorted(result, key=lambda g: (g.primary_version, str(g.primary_event_id))))


class ProgressLogMaintenance:
    def __init__(
        self, policy: ProgressLogPolicy, subscribers: Callable[[], tuple[EventSelector, ...]]
    ) -> None:
        self.policy, self.subscribers = (
            ProgressLogPolicy.model_validate(policy.model_dump()),
            subscribers,
        )

    def _policy(self, scope: ProgressLogScope) -> None:
        if scope.policy_fingerprint != self.policy.fingerprint:
            raise DomainError("CONFLICT", "Progress policy differs", 409)

    def completed(self, db: Session, scope: ProgressLogScope) -> bool:
        self._policy(scope)
        old = db.get(AuditEntry, str(receipt_id(scope)), populate_existing=True)
        if old is None:
            return False
        if old.action != COMPLETE or old.changes.get("scope_fingerprint") != scope.fingerprint:
            raise DomainError("CONFLICT", "Progress completion receipt differs", 409)
        return True

    def candidates(self, db: Session, scope: ProgressLogScope) -> tuple[ProgressLogGroup, ...]:
        if self.completed(db, scope):
            return ()
        events, audits = ProgressLogRepository(db, self.policy).inventory(scope)
        return grouped(scope, self.policy, events, audits)

    def removable_groups(
        self, db: Session, groups: tuple[ProgressLogGroup, ...]
    ) -> tuple[ProgressLogGroup, ...]:
        if not groups:
            return ()
        if any(
            s.event_version == 1 and s.event_type in self.policy.types for s in self.subscribers()
        ):
            return ()
        removable = ProgressLogRepository(db, self.policy).removable(
            tuple(str(t.event_id) for g in groups for t in g.targets)
        )
        return tuple(g for g in groups if all(str(t.event_id) in removable for t in g.targets))

    def expire(
        self, db: Session, scope: ProgressLogScope, groups: tuple[ProgressLogGroup, ...]
    ) -> int:
        if not 1 <= len(groups) <= 64:
            raise ValueError("Progress removal requires one to64 exact groups")
        scope = ProgressLogScope.model_validate(scope.model_dump(mode="json"))
        groups = tuple(ProgressLogGroup.model_validate(g.model_dump(mode="json")) for g in groups)
        self._policy(scope)
        targets = tuple(t for g in groups for t in g.targets)
        ids = tuple(str(t.event_id) for t in targets)
        audit_ids = tuple(str(t.audit_id) for t in targets)
        if len(set(ids)) != len(ids) or len(set(audit_ids)) != len(audit_ids):
            raise DomainError("CONFLICT", "Progress group references overlap", 409)
        request_fp = digest(scope) + ":" + ",".join(digest(g) for g in groups)
        batch_id = uuid5(scope.id, request_fp)
        previous = db.get(AuditEntry, str(batch_id))
        if previous is not None:
            if (
                previous.action != ACTION
                or previous.changes.get("scope_fingerprint") != scope.fingerprint
            ):
                raise DomainError("CONFLICT", "Progress batch receipt differs", 409)
            if LogExpiryRepository(db).remaining(ids, audit_ids):
                raise DomainError("CONFLICT", "Retired progress logs reappeared", 409)
            return 0
        if any(
            s.event_version == 1 and s.event_type in self.policy.types for s in self.subscribers()
        ):
            raise DomainError("CONFLICT", "Progress events have a registered consumer", 409)
        if ProgressLogRepository(db, self.policy).removable(ids) != set(ids):
            raise DomainError("CONFLICT", "Progress delivery references are still live", 409)
        outbox, events, audits = LogExpiryRepository(db).locked(ids, audit_ids)
        # A peer may have committed the same batch while we waited on Outbox.
        previous = db.get(AuditEntry, str(batch_id), populate_existing=True)
        if previous is not None:
            if (
                previous.action != ACTION
                or previous.changes.get("scope_fingerprint") != scope.fingerprint
                or LogExpiryRepository(db).remaining(ids, audit_ids)
            ):
                raise DomainError("CONFLICT", "Progress peer receipt differs", 409)
            return 0
        if (
            len(outbox) != len(ids)
            or len(events) != len(ids)
            or len(audits) != len(ids)
            or any(o.published_at is not None for o in outbox)
            or has_event_publications_in_transaction(db, ids)
        ):
            raise DomainError("CONFLICT", "Progress logs are published, missing or referenced", 409)
        fresh = grouped(
            scope,
            self.policy,
            # The owning domain has already closed/deleted the exact job/op FK closure.
            # Its legal writer cannot append another transition to the removed job.
            # Recheck original metadata by the four locked event/audit PKs; this does
            # not claim to detect arbitrary later hand-written historical events.
            [event_snapshot(e) for e in events],
            [audit_snapshot(a) for a in audits],
        )
        if fresh != groups:
            raise DomainError("CONFLICT", "Original progress groups changed", 409)
        if ProgressLogRepository(db, self.policy).removable(ids) != set(ids):
            raise DomainError("CONFLICT", "Progress delivery references changed", 409)
        if any(
            s.event_version == 1 and s.event_type in self.policy.types for s in self.subscribers()
        ):
            raise DomainError("CONFLICT", "Progress consumer registry changed", 409)
        LogExpiryRepository(db).delete(ids, audit_ids)
        db.add(
            AuditEntry(
                id=str(batch_id),
                actor="core-progress-maintenance",
                action=ACTION,
                target=str(scope.id),
                request_id=str(scope.id),
                recorded_at=datetime.now(UTC),
                changes={
                    "scope_fingerprint": scope.fingerprint,
                    "source_evidence_fingerprint": scope.source_evidence_fingerprint,
                    "target_fingerprint": hashlib.sha256(request_fp.encode()).hexdigest(),
                    "events": len(ids),
                    "audits": len(audit_ids),
                    "outboxes": len(outbox),
                    "groups": len(groups),
                    "first_version": groups[0].primary_version,
                    "last_version": groups[-1].primary_version,
                },
            )
        )
        db.flush()
        return len(groups)

    def complete(self, db: Session, scope: ProgressLogScope) -> None:
        if not self.completed(db, scope):
            db.add(
                AuditEntry(
                    id=str(receipt_id(scope)),
                    actor="core-progress-maintenance",
                    action=COMPLETE,
                    target=str(scope.id),
                    request_id=str(scope.id),
                    recorded_at=datetime.now(UTC),
                    changes={
                        "scope_fingerprint": scope.fingerprint,
                        "source_evidence_fingerprint": scope.source_evidence_fingerprint,
                        "through_version": scope.through_version,
                    },
                )
            )
            db.flush()

    def failure_count(self, db: Session, scope: ProgressLogScope) -> int:
        rows = [db.get(AuditEntry, str(uuid5(scope.id, "failure:" + str(i)))) for i in range(1, 4)]
        if any(
            r is not None
            and (
                r.action != "core.history.progress_scope_failed"
                or r.changes.get("scope_fingerprint") != scope.fingerprint
            )
            for r in rows
        ):
            raise DomainError("CONFLICT", "Progress failure receipt differs", 409)
        return sum(r is not None for r in rows)

    def record_failure(self, db: Session, scope: ProgressLogScope, code: str) -> int:
        count = self.failure_count(db, scope)
        if count < 3:
            count += 1
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "failure:" + str(count))),
                    actor="core-progress-maintenance",
                    action="core.history.progress_scope_failed",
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
