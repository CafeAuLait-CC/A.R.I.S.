"""Core removes only exact normal children; original parent/version evidence stays."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import (
    ChildLogFact,
    ChildLogGroup,
    ChildLogPolicy,
    ChildLogVersionRange,
)
from aris.core.contracts import DomainError
from aris.core.derived_log_repo import ChildLogRepository
from aris.core.log_expiry_repo import LogExpiryRepository, event_snapshot
from aris.core.log_expiry_schemas import digest
from aris.core.progress_log_repo import audit_snapshot
from aris.core.progress_log_schemas import ProgressAuditSnapshot, ProgressLogScope
from aris.core.relay.schemas import EventEnvelope, EventSelector

ACTION = "core.history.normal_child_logs_retired"
COMPLETE = "core.history.normal_child_scope_completed"
FAILED = "core.history.normal_child_scope_failed"


def original_pairs(
    events: list[EventEnvelope], audits: list[ProgressAuditSnapshot]
) -> tuple[tuple[ChildLogFact, ...], frozenset[str]]:
    by_audit: dict[tuple[str, str, str, str], list[ProgressAuditSnapshot]] = defaultdict(list)
    for a in audits:
        by_audit[(a.actor, a.action, a.target, a.request_id)].append(a)
    pairs, rejected = [], set()
    matched_audits = set()
    for e in events:
        matches = by_audit[(e.actor, e.event_type, e.aggregate_id, e.correlation_id)]
        # Multiple transitions may deliberately share a request id. Their exact
        # recorded time and full payload must still identify one original audit.
        matches = [a for a in matches if a.recorded_at == e.recorded_at and a.changes == e.payload]
        if len(matches) != 1:
            rejected.add(e.aggregate_id)
            continue
        try:
            pairs.append(ChildLogFact(event=e, audit=matches[0]))
            matched_audits.add(matches[0].id)
        except (ValueError, TypeError, KeyError):
            rejected.add(e.aggregate_id)
    rejected.update(a.target for a in audits if a.id not in matched_audits)
    return tuple(pairs), frozenset(rejected)


class ChildLogMaintenance:
    def __init__(
        self, policy: ChildLogPolicy, subscribers: Callable[[], tuple[EventSelector, ...]]
    ) -> None:
        self.policy, self.subscribers = policy, subscribers

    def _policy(self, scope: ProgressLogScope) -> None:
        if scope.policy_fingerprint != self.policy.fingerprint:
            raise DomainError("CONFLICT", "Normal child policy differs", 409)

    def candidate_anchors(
        self,
        db: Session,
        scope: ProgressLogScope,
        *,
        field: str,
        parent: str,
        target: Callable[[str], str],
    ) -> tuple[str, ...]:
        """Only prune impossible groups. Positive matches still require full facts."""
        self._policy(scope)
        if self.policy.anchor_type is None or parent not in self.policy.parent_types:
            raise ValueError("Invalid anchor or required parent")
        repo = ChildLogRepository(db)
        values = repo.anchor_values(scope, self.policy.anchor_type, field)
        mapping = {v: target(v) for v in values}
        present = repo.present_targets((parent,), tuple(mapping.values()))
        # Exceptions anywhere in the chain veto it, including after the cutoff.
        present -= repo.present_targets(self.policy.exception_types, tuple(present))
        return tuple(v for v, key in mapping.items() if key in present)

    def facts(
        self,
        db: Session,
        scope: ProgressLogScope,
        *,
        ids: tuple[str, ...] | None = None,
        anchor_filter: tuple[str, tuple[str, ...]] | None = None,
    ) -> tuple[tuple[ChildLogFact, ...], frozenset[str]]:
        self._policy(scope)
        if ids is None and self.policy.anchor_type is None:
            raise ValueError("An anchor-free policy requires explicit bounded original IDs")
        types = (
            (self.policy.anchor_type,)
            if ids is None and self.policy.anchor_type is not None
            else (self.policy.primary_type, *self.policy.parent_types, *self.policy.exception_types)
        )
        if anchor_filter is not None and ids is not None:
            raise ValueError("A parent history must be read in full")
        return original_pairs(
            *ChildLogRepository(db).inventory(scope, types, ids, anchor_filter=anchor_filter)
        )

    def retired_versions(
        self, db: Session, scope: ProgressLogScope
    ) -> tuple[ChildLogVersionRange, ...]:
        self._policy(scope)
        if not self.policy.version_receipts:
            raise ValueError("This policy retains only compact batch receipts")
        rows = list(
            db.scalars(
                select(AuditEntry)
                .where(
                    AuditEntry.action == ACTION,
                    AuditEntry.changes["aggregate_id"].as_string() == scope.aggregate_id,
                    AuditEntry.changes["policy_fingerprint"].as_string() == self.policy.fingerprint,
                )
                .limit(4097)
            )
        )
        if len(rows) > 4096:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Normal version receipt inventory is bounded", 503
            )
        ranges: list[ChildLogVersionRange] = []
        for row in rows:
            try:
                saved = row.changes
                encoded = saved["version_receipt"]
                if not isinstance(encoded, str) or len(encoded.encode()) > 32768:
                    raise ValueError("Normal version receipt is not bounded canonical text")
                receipt = json.loads(encoded)
                if json.dumps(receipt, sort_keys=True, separators=(",", ":")) != encoded:
                    raise ValueError("Normal version receipt is not canonical")
                parsed = tuple(ChildLogVersionRange.model_validate(v) for v in receipt["ranges"])
                raw = json.dumps(
                    [v.model_dump(mode="json") for v in parsed],
                    sort_keys=True,
                    separators=(",", ":"),
                )
                original_scope = ProgressLogScope.model_validate(receipt["original_scope"])
                if not isinstance(saved["target_fingerprint"], str):
                    raise ValueError("Normal target fingerprint is unavailable")
                if (
                    row.actor != "core-normal-child-maintenance"
                    or not 1 <= len(parsed) <= 32
                    or original_scope.aggregate_id != scope.aggregate_id
                    or original_scope.policy_fingerprint != self.policy.fingerprint
                    or original_scope.through_version > scope.through_version
                    or original_scope.before > scope.before
                    or original_scope.fingerprint != saved["scope_fingerprint"]
                    or original_scope.source_evidence_fingerprint
                    != saved["source_evidence_fingerprint"]
                    or row.target != str(original_scope.id)
                    or sum(v.last_version - v.first_version + 1 for v in parsed) != saved["groups"]
                    or any(saved[k] != saved["groups"] for k in ("events", "audits", "outboxes"))
                    or row.id != str(uuid5(UUID(row.target), saved["target_fingerprint"]))
                    or row.target != row.request_id
                    or hashlib.sha256(raw.encode()).hexdigest()
                    != saved["version_ranges_fingerprint"]
                ):
                    raise ValueError("Normal version receipt differs")
                ranges.extend(parsed)
            except (ValueError, TypeError, KeyError):
                raise DomainError(
                    "CONFLICT", "Original normal version receipt is inconsistent", 409
                ) from None
        return tuple(ranges)

    def removable_groups(
        self, db: Session, groups: tuple[ChildLogGroup, ...]
    ) -> tuple[ChildLogGroup, ...]:
        if not groups or any(
            s.event_version == 1 and s.event_type in self.policy.types for s in self.subscribers()
        ):
            return ()
        facts = tuple(
            sorted({str(f.event.event_id) for g in groups for f in (g.primary, *g.parents)})
        )
        approved = ChildLogRepository(db).removable(
            tuple(str(g.primary.event.event_id) for g in groups), facts
        )
        return tuple(g for g in groups if str(g.primary.event.event_id) in approved)

    def expire(
        self, db: Session, scope: ProgressLogScope, groups: tuple[ChildLogGroup, ...]
    ) -> int:
        self._policy(scope)
        if not 1 <= len(groups) <= 32:
            raise ValueError("Normal child removal requires one to32 original groups")
        groups = tuple(ChildLogGroup.model_validate(g) for g in groups)
        if len({g.primary.event.event_id for g in groups}) != len(groups) or any(
            g.primary.event.event_type != self.policy.primary_type
            or any(f.event.event_type not in self.policy.types for f in g.parents)
            or any(
                max(f.event.occurred_at, f.event.recorded_at, f.audit.recorded_at) >= scope.before
                for f in (g.primary, *g.parents)
            )
            for g in groups
        ):
            raise DomainError("CONFLICT", "Normal child facts differ from their scope", 409)
        expected: dict[str, ChildLogFact] = {}
        parent_ids: set[str] = set()
        for group in groups:
            parent_ids.update(str(f.event.event_id) for f in group.parents)
            for fact in (group.primary, *group.parents):
                key = str(fact.event.event_id)
                if key in expected and expected[key] != fact:
                    raise DomainError("CONFLICT", "Shared parent has different original facts", 409)
                expected[key] = fact
        if len(expected) > 8192 or len({f.audit.id for f in expected.values()}) != len(expected):
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Normal child parent set is bounded", 503)
        primary = tuple(str(g.primary.event.event_id) for g in groups)
        if set(primary) & parent_ids:
            raise DomainError("CONFLICT", "A retained parent cannot also be removed", 409)
        # One call may contain32 children sharing thousands of original parents.
        # Validate shared facts first, then serialize each exact target once.
        targets = {key: fact.target for key, fact in expected.items()}
        target_digests = {key: digest(target) for key, target in targets.items()}
        parents_digest = ",".join(target_digests[key] for key in sorted(parent_ids))
        target_fp = hashlib.sha256(
            (
                scope.fingerprint
                + ":"
                + ",".join(target_digests[key] for key in primary)
                + ":"
                + parents_digest
            ).encode()
        ).hexdigest()
        id = uuid5(scope.id, target_fp)
        repo = LogExpiryRepository(db)
        primary_audits = tuple(str(g.primary.audit.id) for g in groups)

        def replay() -> bool:
            old = db.get(AuditEntry, str(id), populate_existing=True)
            if old is None:
                return False
            if (
                old.action != ACTION
                or old.actor != "core-normal-child-maintenance"
                or old.target != str(scope.id)
                or old.request_id != str(scope.id)
                or old.changes.get("scope_fingerprint") != scope.fingerprint
                or old.changes.get("source_evidence_fingerprint")
                != scope.source_evidence_fingerprint
                or old.changes.get("target_fingerprint") != target_fp
                or repo.remaining(primary, primary_audits)
            ):
                raise DomainError("CONFLICT", "Normal child batch receipt differs", 409)
            return True

        if replay():
            return 0
        parent_payloads = tuple(
            json.dumps(f.event.payload, sort_keys=True)
            for key, f in expected.items()
            if key not in primary
        )
        if any(id in body for body in parent_payloads for id in primary):
            raise DomainError("CONFLICT", "Retained parent payload still names its child", 409)
        # The composition may cheaply filter pins first. Authority is the
        # fresh check below after the publisher's Outbox-first locks, not a
        # redundant unlocked scan before acquiring those same locks.
        outboxes, events, audits = repo.locked(
            tuple(sorted(expected)), tuple(sorted({str(f.audit.id) for f in expected.values()}))
        )
        if replay():
            return 0
        fresh, rejected = original_pairs(
            [event_snapshot(e) for e in events], [audit_snapshot(a) for a in audits]
        )
        if (
            rejected
            or len(outboxes) != len(expected)
            or {str(f.event.event_id): f for f in fresh} != expected
            or self.removable_groups(db, groups) != groups
        ):
            raise DomainError("CONFLICT", "Original normal child or parent facts changed", 409)
        versions: dict[tuple[str, str], list[int]] = defaultdict(list)
        parent_fingerprints: dict[tuple[str, ...], str] = {}
        for group in groups:
            keys = tuple(sorted(str(f.event.event_id) for f in group.parents))
            if keys not in parent_fingerprints:
                parent_fingerprints[keys] = hashlib.sha256(
                    ",".join(target_digests[key] for key in keys).encode()
                ).hexdigest()
            versions[(group.primary.event.aggregate_id, parent_fingerprints[keys])].append(
                group.primary.event.aggregate_version
            )
        ranges = []
        for (aggregate, parent_fp), selected_versions in sorted(versions.items()):
            if len(set(selected_versions)) != len(selected_versions):
                raise DomainError("CONFLICT", "Duplicate normal child version", 409)
            first = last = -1
            for version in sorted(selected_versions):
                if first < 0:
                    first = last = version
                elif version == last + 1:
                    last = version
                else:
                    ranges.append(
                        ChildLogVersionRange(
                            aggregate_id=aggregate,
                            first_version=first,
                            last_version=last,
                            parent_fingerprint=parent_fp,
                        )
                    )
                    first = last = version
            ranges.append(
                ChildLogVersionRange(
                    aggregate_id=aggregate,
                    first_version=first,
                    last_version=last,
                    parent_fingerprint=parent_fp,
                )
            )
        if sum(v.last_version - v.first_version + 1 for v in ranges) != len(groups):
            raise DomainError(
                "CONFLICT", "Normal child receipt does not match exact deleted versions", 409
            )
        range_json = [v.model_dump(mode="json") for v in ranges]
        repo.delete(primary, primary_audits)
        db.add(
            AuditEntry(
                id=str(id),
                actor="core-normal-child-maintenance",
                action=ACTION,
                target=str(scope.id),
                request_id=str(scope.id),
                recorded_at=datetime.now(UTC),
                changes={
                    "scope_fingerprint": scope.fingerprint,
                    "source_evidence_fingerprint": scope.source_evidence_fingerprint,
                    "target_fingerprint": target_fp,
                    "groups": len(groups),
                    "aggregate_id": scope.aggregate_id,
                    "policy_fingerprint": self.policy.fingerprint,
                    **(
                        {
                            "version_receipt": json.dumps(
                                {
                                    "original_scope": scope.model_dump(mode="json"),
                                    "ranges": range_json,
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            "version_ranges_fingerprint": hashlib.sha256(
                                json.dumps(
                                    range_json, sort_keys=True, separators=(",", ":")
                                ).encode()
                            ).hexdigest(),
                        }
                        if self.policy.version_receipts
                        else {
                            "receipt_mode": "compact_normal_pairs",
                            "parent_fingerprint": hashlib.sha256(
                                parents_digest.encode()
                            ).hexdigest(),
                        }
                    ),
                    "events": len(groups),
                    "audits": len(groups),
                    "outboxes": len(groups),
                },
            )
        )
        db.flush()
        return len(groups)

    def completed(self, db: Session, scope: ProgressLogScope) -> bool:
        self._policy(scope)
        row = db.get(AuditEntry, str(uuid5(scope.id, "complete")), populate_existing=True)
        if row is None:
            return False
        if row.action != COMPLETE or row.changes.get("scope_fingerprint") != scope.fingerprint:
            raise DomainError("CONFLICT", "Normal child completion differs", 409)
        return True

    def complete(self, db: Session, scope: ProgressLogScope) -> None:
        if not self.completed(db, scope):
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "complete")),
                    actor="core-normal-child-maintenance",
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
            and (r.action != FAILED or r.changes.get("scope_fingerprint") != scope.fingerprint)
            for r in rows
        ):
            raise DomainError("CONFLICT", "Normal child failure receipt differs", 409)
        return sum(r is not None for r in rows)

    def record_failure(self, db: Session, scope: ProgressLogScope, code: str) -> int:
        count = self.failure_count(db, scope)
        if count < 3:
            count += 1
            db.add(
                AuditEntry(
                    id=str(uuid5(scope.id, "failure:" + str(count))),
                    actor="core-normal-child-maintenance",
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
