"""Core-only wide parent metadata, with exact old receipts and no cross-call cache."""

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError

from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import ChildLogFact, ChildLogGroup, ChildLogPolicy
from aris.core.child_log_service import ACTION, ChildLogMaintenance
from aris.core.commands.budgets import owned_transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import build_engine, session_factory
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.log_expiry_schemas import digest
from aris.core.progress_log_schemas import ProgressLogScope

AT = datetime(2026, 11, 22, tzinfo=UTC)


@pytest.mark.parametrize("version_receipts", [True, False])
def test_wide_shared_parents_keep_original_fingerprints_and_fresh_validation(
    settings, monkeypatch, version_receipts, record_property
):
    policy = ChildLogPolicy(
        primary_type="fixture.enqueued",
        parent_types=("fixture.observed", "fixture.dispatched", "fixture.accepted"),
        context_fingerprint="a" * 64,
        version_receipts=version_receipts,
    )
    core = ChildLogMaintenance(policy, lambda: ())
    scope = ProgressLogScope(
        id=uuid5(NAMESPACE_URL, "wide-parent-scope-" + str(version_receipts)),
        policy_fingerprint=policy.fingerprint,
        aggregate_id="fixture-node",
        through_version=32,
        before=AT + timedelta(days=1),
        source_evidence_fingerprint="b" * 64,
    )
    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    events, audits = [], []
    for index in range(3133):
        primary = index >= 3101
        type = policy.primary_type if primary else policy.parent_types[index % 3]
        id = uuid5(scope.id, "event-" + str(index))
        at = AT + timedelta(microseconds=index)
        payload = {"index": index, "fingerprint": hashlib.sha256(str(index).encode()).hexdigest()}
        events.append(
            dict(
                event_id=str(id),
                event_type=type,
                event_version=1,
                aggregate_type="fixture_plan",
                aggregate_id="fixture-layout",
                aggregate_version=index - 3100 if primary else index + 1,
                occurred_at=at,
                recorded_at=at,
                actor="fixture",
                correlation_id="shared-request",
                causation_id=str(uuid5(scope.id, "original-source")),
                payload=payload,
            )
        )
        audits.append(
            dict(
                id=str(uuid5(scope.id, "audit-" + str(index))),
                actor="fixture",
                action=type,
                target="fixture-layout",
                request_id="shared-request",
                recorded_at=at,
                changes=payload,
            )
        )
    try:
        with sessions.begin() as db:
            db.execute(insert(DomainEvent), events)
            db.execute(insert(AuditEntry), audits)
            db.execute(
                insert(OutboxEntry), [dict(event_id=e["event_id"], created_at=AT) for e in events]
            )
        with sessions() as db:
            facts, rejected = core.facts(db, scope, ids=("fixture-layout",))
            assert not rejected and len(facts) == 3133
        parents = tuple(f for f in facts if f.event.event_type != policy.primary_type)
        children = sorted(
            (f for f in facts if f.event.event_type == policy.primary_type),
            key=lambda f: f.event.aggregate_version,
        )
        groups = tuple(ChildLogGroup(primary=f, parents=parents) for f in children)
        expected_parent = groups[0].parent_fingerprint
        originals = {str(f.event.event_id): f.target for f in parents}
        expected_target = hashlib.sha256(
            (
                scope.fingerprint
                + ":"
                + ",".join(digest(g.primary.target) for g in groups)
                + ":"
                + ",".join(digest(originals[k]) for k in sorted(originals))
            ).encode()
        ).hexdigest()
        calls = Counter()
        original = ChildLogFact.target.fget

        def measured_target(fact):
            calls[fact.event.event_id] += 1
            return original(fact)

        monkeypatch.setattr(ChildLogFact, "target", property(measured_target))
        target = str(groups[0].primary.event.event_id)
        with engine.begin() as db:
            db.execute(
                text(
                    "CREATE TABLE wide_child_pin (id varchar(36) PRIMARY KEY "
                    "REFERENCES domain_events(event_id))"
                )
            )
            db.execute(text("INSERT INTO wide_child_pin VALUES (:id)"), {"id": target})
        with pytest.raises(DBAPIError), sessions.begin() as db:
            core.expire(db, scope, groups)
        with engine.begin() as db:
            db.execute(text("DROP TABLE wide_child_pin"))
        with sessions() as db:
            assert db.get(DomainEvent, target) is not None
            assert not list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))
        calls.clear()
        began = monotonic()
        with sessions() as db, db.begin(), owned_transaction_budget(db, 1000, 2000, 10000):
            assert core.expire(db, scope, groups) == 32
        elapsed = monotonic() - began
        assert elapsed < 10 and len(calls) == 3133 and max(calls.values()) == 1
        with sessions() as db:
            row = db.get(AuditEntry, str(uuid5(scope.id, expected_target)))
            assert row is not None and row.changes["target_fingerprint"] == expected_target
            if version_receipts:
                ranges = json.loads(row.changes["version_receipt"])["ranges"]
                assert len(ranges) == 1 and ranges[0]["parent_fingerprint"] == expected_parent
                assert (ranges[0]["first_version"], ranges[0]["last_version"]) == (1, 32)
            else:
                assert row.changes["parent_fingerprint"] == expected_parent
            assert all(db.get(DomainEvent, str(f.event.event_id)) is not None for f in parents)
        calls.clear()
        with sessions.begin() as db:
            assert core.expire(db, scope, groups) == 0
        assert len(calls) == 3133 and max(calls.values()) == 1
        # A prior successful call must not authorize mutated parent data or
        # contradictory duplicates, including when a compact replay exists.
        old = parents[0]
        changed = {**old.event.payload, "changed": True}
        wrong = old.model_copy(
            update={
                "event": old.event.model_copy(update={"payload": changed}),
                "audit": old.audit.model_copy(update={"changes": changed}),
            }
        )
        altered = groups[0].model_copy(update={"parents": (wrong, *parents[1:])})
        with pytest.raises(DomainError), sessions.begin() as db:
            core.expire(db, scope, (altered, *groups[1:]))
        changed_all = tuple(g.model_copy(update={"parents": (wrong, *parents[1:])}) for g in groups)
        with pytest.raises(DomainError), sessions.begin() as db:
            core.expire(db, scope, changed_all)
        record_property("wide_parent_count", len(parents))
        record_property("child_count", 32)
        record_property("distinct_target_serializations", 3133)
        record_property("expiry_seconds", elapsed)
    finally:
        engine.dispose()
