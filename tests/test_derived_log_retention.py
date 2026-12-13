"""Actual source/closed-week fixtures verify the conservative normal-pair owner."""

import hashlib
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.derived_log_retention import POLICY, DerivedLogRetention
from aris.apps.ops.weekly_retention import WeeklyRetentionConfig
from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.derived_log_repo import DerivedLogRepository
from aris.core.derived_log_service import ACTION, COMPLETE
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.relay.schemas import EventSelector
from aris.modules.lyra.derived_log_reader import ClosedDerivedLogReference
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from tests.test_ledger_operation_retirement import append_future_sampling
from tests.test_trace_capsule_retirement import (
    admin_state,
    closed_capsules,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]


def prepared(verified_week, monkeypatch, on_time_weekly_recording):
    schedules, definition, producer, clock, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    retention = DerivedLogRetention(
        schedules.sessions,
        tuple(capsules.traces.plans.values()),
        enabled=True,
        clock=schedules.clock,
    )
    assert retention.discover() == 1
    key = next(iter(retention.pending))
    _, scope, _ = retention.pending[key]
    with schedules.sessions() as db:
        groups = retention.candidates(db, scope)
    assert groups, "Real producer fixture needs normal derivation and accepted-window Core anchors"
    return schedules, definition, producer, clock, capsules, retention, key, scope, groups


def reference(g):
    return ClosedDerivedLogReference(
        derivation_id=g.primary.metadata.record_id,
        source_record_id=g.anchor.source_record_id,
        window_key=g.anchor.metadata.window_key,
        acceptance_fingerprint=g.anchor.metadata.fingerprint,
    )


def counts(sessions):
    with sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(t))
            for t in (DomainEvent, AuditEntry, OutboxEntry)
        )


def other_hash(sessions):
    with sessions() as db:
        values = [
            tuple(r)
            for r in db.execute(
                select(DomainEvent.event_id, DomainEvent.event_type, DomainEvent.payload)
                .where(DomainEvent.event_type != POLICY.primary_type)
                .order_by(DomainEvent.event_id)
            )
        ]
        values += [
            tuple(r)
            for r in db.execute(
                text(
                    "SELECT snapshot_id,fingerprint,canonical_rollup "
                    "FROM usage_daily_rollups ORDER BY snapshot_id"
                )
            )
        ]
        values += [
            tuple(r)
            for r in db.execute(
                text(
                    "SELECT id,fingerprint,canonical_result "
                    "FROM weekly_daily_coverage_results ORDER BY id"
                )
            )
        ]
    return hashlib.sha256(repr(values).encode()).hexdigest()


def test_real_source_chain_before_and_after_header_expiry_and_replay(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, definition, producer, clock, capsules, retention, key, scope, groups = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    config = WeeklyRetentionConfig(database_url="sqlite+pysqlite:///fixture", plans=(definition,))
    assert (
        not config.derivation_progress_logs_enabled
        and "derivation_progress_logs_enabled" not in config.model_dump_json()
    )
    with pytest.raises(ValueError):
        WeeklyRetentionConfig.model_validate(
            {**config.model_dump(), "derivation_progress_logs_enabled": True}
        )
    refs = tuple(reference(g) for g in groups[:64])
    with schedules.sessions.begin() as db:
        approved = retention.reader.disposed_in_transaction(db, retention.proofs[key], refs)
        assert approved, (
            "Do not loosen absent original source/closed ownership to manufacture eligibility"
        )
        wrong = refs[0].model_copy(update={"derivation_id": uuid4()})
        assert not retention.reader.disposed_in_transaction(db, retention.proofs[key], (wrong,))
        unknown = refs[0].model_copy(update={"source_record_id": uuid4()})
        assert not retention.reader.disposed_in_transaction(db, retention.proofs[key], (unknown,))
    assert capsules.discover() == 1
    for _ in range(8):
        status = capsules.run_once()
        assert status["state"] in {"ready", "completed", "waiting"}, status
        if status["state"] in {"completed", "waiting"}:
            break
    with schedules.sessions.begin() as db:
        assert any(
            r.canonical_receipt.startswith('{"assessment_scope":"retired_trace_capsule_detail"')
            for r in db.scalars(select(TraceRetirementRow))
        )
        assert retention.reader.disposed_in_transaction(db, retention.proofs[key], refs) == approved
    original = other_hash(schedules.sessions)
    before = counts(schedules.sessions)
    scans = []
    inventory = DerivedLogRepository.inventory

    def observed(repo, *args):
        scans.append(True)
        return inventory(repo, *args)

    monkeypatch.setattr(DerivedLogRepository, "inventory", observed)
    total = 0
    for _ in range(20):
        current = retention.run_once()
        assert current["state"] in {"ready", "completed"}, current
        total += int(current.get("groups", 0))
        if current["state"] == "completed":
            break
    assert total > 0 and retention.next_due_at() is None and retention.discover() == 0
    assert (
        counts(schedules.sessions)[0] == before[0] - total
        and counts(schedules.sessions)[2] == before[2] - total
    )
    assert other_hash(schedules.sessions) == original
    with schedules.sessions() as db:
        receipts = list(
            db.scalars(select(AuditEntry).where(AuditEntry.action.in_((ACTION, COMPLETE))))
        )
        assert receipts and all(
            not any(k in r.changes for k in ("targets", "event_ids", "window_key", "derivation_id"))
            for r in receipts
        )
        assert sum(r.changes.get("groups", 0) for r in receipts) == total
    restarted = DerivedLogRetention(
        schedules.sessions, retention.plans, enabled=True, clock=schedules.clock
    )
    assert restarted.discover() == 0 and restarted.run_once() == {"state": "idle"}
    new_head = append_future_sampling(
        schedules, definition, clock, verified_week[4], verified_week[6], monkeypatch
    )
    assert new_head.revision > 0
    clock["now"] += timedelta(days=7)
    assert restarted.discover() == 0 and len(scans) == 1


def test_atomic_unknown_fk_wrong_hash_and_semantic_references_keep_originals(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, definition, producer, clock, capsules, retention, key, scope, groups = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    with schedules.sessions.begin() as db:
        approved = retention.reader.disposed_in_transaction(
            db, retention.proofs[key], tuple(reference(g) for g in groups[:64])
        )
    group = next(g for g in groups if g.primary.metadata.record_id in approved)
    before = counts(schedules.sessions)
    wrong = group.model_copy(
        update={
            "primary": group.primary.model_copy(
                update={
                    "target": group.primary.target.model_copy(
                        update={"audit_fingerprint": "f" * 64}
                    )
                }
            )
        }
    )
    with pytest.raises(DomainError):
        with schedules.sessions.begin() as db:
            retention.core.expire(db, scope, (wrong,))
    assert counts(schedules.sessions) == before
    engine = schedules.sessions.kw["bind"]

    def interrupt(conn, cursor, sql, *unused):
        if sql.lower().startswith("delete from domain_events"):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Injected deletion interruption", 503)

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(DomainError):
            with schedules.sessions.begin() as db:
                retention.core.expire(db, scope, (group,))
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert counts(schedules.sessions) == before
    with schedules.sessions.begin() as db:
        db.execute(
            text(
                "CREATE TABLE derived_test_reference (id integer PRIMARY KEY,"
                "event_id varchar(36) REFERENCES domain_events(event_id))"
            )
        )
        db.execute(
            text("INSERT INTO derived_test_reference VALUES (1,:id)"),
            {"id": str(group.primary.target.event_id)},
        )
    try:
        with pytest.raises(DBAPIError):
            with schedules.sessions.begin() as db:
                retention.core.expire(db, scope, (group,))
        assert counts(schedules.sessions) == before
    finally:
        with schedules.sessions.begin() as db:
            db.execute(text("DROP TABLE derived_test_reference"))
    with schedules.sessions() as db:
        e = db.get(DomainEvent, str(group.primary.target.event_id))
        assert e is not None
        db.add(
            DomainEvent(
                event_id=str(uuid4()),
                event_type="test.retained_cause",
                event_version=1,
                aggregate_type="test",
                aggregate_id="kept",
                aggregate_version=1,
                occurred_at=e.occurred_at,
                recorded_at=e.recorded_at,
                actor="test",
                correlation_id="test",
                causation_id=e.event_id,
                payload={},
            )
        )
        db.flush()
        assert not retention.core.removable_groups(db, (group,))
        db.rollback()
    with monkeypatch.context() as patch:
        patch.setattr(
            retention.core,
            "subscribers",
            lambda: (EventSelector(event_type=POLICY.primary_type, event_version=1),),
        )
        with schedules.sessions() as db:
            assert not retention.core.removable_groups(db, (group,))
    # A stopped original scope is recovered explicitly, never by clearing history.
    plan = retention.pending[key][0]
    retention.pending[key] = (plan, scope, (group,))
    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        for expected in ("waiting", "waiting", "failed"):
            assert retention.run_once()["state"] == expected
            clock["now"] += timedelta(seconds=30)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert retention.next_due_at() is None
    with pytest.raises(DomainError, match="scope changed"):
        retention.retry_scope(scope.id, "0" * 64)
    recovered = retention.retry_scope(scope.id, scope.fingerprint)
    restarted = DerivedLogRetention(
        schedules.sessions, retention.plans, enabled=True, clock=schedules.clock
    )
    assert restarted.discover() == 1 and str(recovered.id) in restarted.pending
    restarted.pending[str(recovered.id)] = (plan, recovered, (group,))
    assert restarted.run_once() == {"state": "completed", "groups": 1, "rows": 3}
    with schedules.sessions.begin() as db:
        assert retention.core.expire(db, recovered, (group,)) == 0
        assert retention.core.failure_count(db, scope) == 3
        assert not retention.core.completed(db, scope)
        assert retention.core.completed(db, recovered)
    with schedules.sessions() as db:
        assert db.get(DomainEvent, str(group.anchor.target.event_id)) is not None


def test_postgresql_derived_pair_serializes_with_real_publisher(
    verified_week, monkeypatch, on_time_weekly_recording
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from aris.core.relay.models import EventPublication
    from aris.core.relay.schemas import ConsumerDefinition
    from aris.core.relay.service import DatabaseEventConsumer, EventRelay
    from tests.test_event_relay import LIMITS

    schedules, definition, producer, clock, capsules, retention, key, scope, groups = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Requires real Outbox locks and publication transaction")
    from tests.progress_log_gate_checks import source_gate_yields_without_spending_failures

    source_gate_yields_without_spending_failures(retention, key, clock, monkeypatch)
    with schedules.sessions.begin() as db:
        approved = retention.reader.disposed_in_transaction(
            db, retention.proofs[key], tuple(reference(g) for g in groups[:64])
        )
    group = next(g for g in groups if g.primary.metadata.record_id in approved)

    class UnexpectedConsumer(DatabaseEventConsumer):
        definition = ConsumerDefinition(
            consumer_id="fixture.derived",
            revision="1",
            events=(EventSelector(event_type=POLICY.primary_type, event_version=1),),
        )

        def consume(self, session, envelope):
            raise AssertionError("Publication only")

    relay = EventRelay(schedules.sessions, [UnexpectedConsumer()], LIMITS)
    gate = Barrier(2)

    def expire():
        gate.wait(timeout=5)
        try:
            with schedules.sessions.begin() as db:
                assert group.primary.metadata.record_id in retention.reader.disposed_in_transaction(
                    db, retention.proofs[key], (reference(group),)
                )
                return retention.core.expire(db, scope, (group,))
        except DomainError as error:
            assert error.code == "CONFLICT"
            return None

    def publish():
        gate.wait(timeout=5)
        return relay.publish_once()

    with ThreadPoolExecutor(max_workers=2) as pool:
        cleanup, publisher = pool.submit(expire), pool.submit(publish)
        removed = cleanup.result(timeout=15)
        publisher.result(timeout=15)
    with schedules.sessions() as db:
        original = db.get(DomainEvent, str(group.primary.target.event_id))
        published = db.get(EventPublication, str(group.primary.target.event_id))
        assert (removed == 1 and original is None and published is None) or (
            removed is None and original is not None and published is not None
        )
        assert db.get(DomainEvent, str(group.anchor.target.event_id)) is not None
