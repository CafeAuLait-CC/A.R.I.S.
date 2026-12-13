"""Original source/producer closure, all-or-nothing logs, and retained dependency guards."""

import pytest
from sqlalchemy import event, func, select, text

from aris.apps.composition.closed_layout_log_retention import ClosedLayoutLogRetention
from aris.apps.composition.derived_log_retention import DerivedLogRetention
from aris.apps.ops.weekly_retention import WeeklyRetentionConfig
from aris.core.audit import AuditEntry
from aris.core.closed_log_service import ACTION, ClosedLogGroup, ClosedLogMaintenance
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.relay.schemas import EventSelector
from tests.test_enqueued_log_retention import (
    admin_state,
    derivations,
    first_recording,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared,
    source_weekly_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "first_recording",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]

pytestmark = pytest.mark.parametrize(
    "verified_week",
    [
        {
            "seed_received_seconds": 7000,
            "health_scan_ticks": 16,
            "prefix_proofs_per_tick": 8,
            "weekly_ticks": 256,
        }
    ],
    indirect=True,
)


def test_real_closed_layout_atomic_expiry_and_original_dependencies(
    verified_week,
    monkeypatch,
    on_time_weekly_recording,
    record_property,
):
    schedules, definition, _, _, _, children, _, _, _, approved = prepared(
        verified_week,
        monkeypatch,
        on_time_weekly_recording,
    )
    config = WeeklyRetentionConfig(database_url="sqlite+pysqlite:///fixture", plans=(definition,))
    assert not config.closed_layout_logs_enabled
    assert "closed_layout" not in config.model_dump_json()
    with pytest.raises(ValueError):
        WeeklyRetentionConfig(
            database_url="sqlite+pysqlite:///fixture",
            plans=(definition,),
            closed_layout_logs_enabled=True,
        )
    owner = ClosedLayoutLogRetention(
        schedules.sessions,
        children.plans,
        layout_method=children.method,
        enabled=True,
        clock=schedules.clock,
    )
    assert owner.discover() == 0, "Original dispatch/derivation owner receipts are required"
    derived = DerivedLogRetention(
        schedules.sessions, children.plans, enabled=True, clock=schedules.clock
    )
    assert derived.discover() == 1
    for worker in (derived, children):
        for _ in range(128):
            outcome = worker.run_once()
            assert outcome["state"] in {"ready", "completed"}, outcome
            if outcome["state"] == "completed":
                break
        else:
            pytest.fail("Fixture did not dispose original children")
    assert owner.discover() == 1
    key = next(iter(owner.pending))
    plan, source, scope, _ = owner.pending[key]
    with schedules.sessions() as db:
        candidates = owner.candidates(db, plan, source)
    positive = next(c for c in candidates if c.reference.layout_key in approved)
    assert not positive.candidates
    group = ClosedLogGroup(
        key=positive.reference.layout_key,
        facts=positive.parents,
        dependent_aggregate_ids=(
            positive.reference.layout_key,
            *(str(a.derivation_id) for a in positive.reference.acceptances),
        ),
    )
    assert {f.event.event_type for f in group.facts} == set(owner.policy.event_types)

    # A genuinely busy source gate yields without consuming a finite failure.
    with monkeypatch.context() as patch:

        def busy(*args):
            raise DomainError("PROGRESS_GATE_BUSY", "Fixture source gate is busy", 503)

        patch.setattr(owner, "candidates", busy)
        assert owner.run_once() == {"state": "waiting", "reason": "PROGRESS_GATE_BUSY"}
        assert owner.failures[key] == 0
    old_owner, old_scope = owner, scope
    with schedules.sessions.begin() as db:
        for _ in range(3):
            old_owner.core.record_failure(db, old_scope, "RETRYABLE_DATABASE_ERROR")
    owner = ClosedLayoutLogRetention(
        schedules.sessions,
        children.plans,
        layout_method=children.method,
        enabled=True,
        clock=schedules.clock,
    )
    assert owner.discover() == 0 and owner.failed_count() == 1
    assert owner.next_due_at() is None
    with pytest.raises(DomainError):
        owner.retry_scope(old_scope.id, "0" * 64)
    scope = owner.retry_scope(old_scope.id, old_scope.fingerprint)
    assert scope.id != old_scope.id
    assert scope.model_dump(exclude={"id"}) == old_scope.model_dump(exclude={"id"})
    with pytest.raises(DomainError):
        owner.retry_scope(old_scope.id, old_scope.fingerprint)
    old_owner.available[key] = schedules.clock()
    assert old_owner.run_once()["state"] == "superseded"
    assert key not in old_owner.pending, "A stale writer must not delete under the old attempt"
    assert owner.discover() == 1
    key = str(scope.id)

    def counts():
        with schedules.sessions() as db:
            return tuple(
                db.scalar(select(func.count()).select_from(model))
                for model in (DomainEvent, OutboxEntry, AuditEntry)
            )

    original = counts()
    subscribed = ClosedLogMaintenance(
        owner.policy,
        lambda: (EventSelector(event_type=owner.policy.event_types[0], event_version=1),),
    )
    with pytest.raises(DomainError):
        with schedules.sessions.begin() as db:
            subscribed.expire(db, scope, group)
    assert counts() == original
    with schedules.sessions() as db:
        entry = db.get(OutboxEntry, str(group.facts[0].event.event_id))
        entry.published_at = schedules.clock()
        db.flush()
        with pytest.raises(DomainError):
            owner.core.expire(db, scope, group)
        db.rollback()
    assert counts() == original

    def interrupt(conn, cursor, statement, *unused):
        if statement.lower().startswith("delete from domain_events"):
            raise DomainError(
                "RETRYABLE_DATABASE_ERROR", "Controlled whole-group interruption", 503
            )

    engine = schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(DomainError):
            with schedules.sessions.begin() as db:
                owner.core.expire(db, scope, group)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert counts() == original
    # An unknown actual FK must prevent the whole transaction, including the
    # already-attempted Outbox deletes and the prospective completion receipt.
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE closed_layout_fk_guard (id varchar PRIMARY KEY, "
                "event_id varchar NOT NULL REFERENCES domain_events(event_id))"
            )
        )
        conn.execute(
            text("INSERT INTO closed_layout_fk_guard VALUES ('pin',:id)"),
            {"id": str(group.facts[0].event.event_id)},
        )
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        with schedules.sessions.begin() as db:
            owner.core.expire(db, scope, group)
    assert counts() == original
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE closed_layout_fk_guard"))
    with schedules.sessions() as db:
        before_other = tuple(
            (str(e.event_id), e.payload)
            for e in db.scalars(
                select(DomainEvent)
                .where(
                    DomainEvent.event_id.not_in(tuple(str(f.event.event_id) for f in group.facts))
                )
                .order_by(DomainEvent.event_id)
            )
        )
        assert owner.core.removable(db, group)
    # The real writer, not a mirrored implementation, removes the entire group.
    with schedules.sessions.begin() as db:
        assert owner.history.reader.disposed_layouts_in_transaction(
            db, owner.history.proofs[str(source.id)], (positive.reference,)
        )
        assert owner.core.expire(db, scope, group) == len(group.facts)
    with schedules.sessions.begin() as db:
        assert owner.core.expire(db, scope, group) == 0
    with schedules.sessions() as db:
        after_other = tuple(
            (str(e.event_id), e.payload)
            for e in db.scalars(select(DomainEvent).order_by(DomainEvent.event_id))
        )
        assert before_other == after_other
        receipts = list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))
        assert len(receipts) == 1
        assert not any(
            name in receipts[0].changes for name in ("ids", "targets", "payload", "facts")
        )
    assert counts() == (
        original[0] - len(group.facts),
        original[1] - len(group.facts),
        original[2] - len(group.facts) + 1,
    )
    record_property("retired_original_group_pairs", len(group.facts))
    # Re-discovery sees only the remaining original groups; no fake data is
    # reconstructed from the group digest after the selected group's deletion.
    owner.pending[key] = (plan, source, scope, None)
    for _ in range(128):
        outcome = owner.run_once()
        assert outcome["state"] in {"ready", "completed"}, outcome
        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Bounded whole-group worker did not complete")
    assert owner.next_due_at() is None and owner.run_once() == {"state": "idle"}
    with schedules.sessions() as db:
        assert owner.core.failure_count(db, old_scope) == 3
        assert owner.core.failure_count(db, scope) == 0
    with pytest.raises(DomainError):
        owner.retry_scope(scope.id, scope.fingerprint)
    restarted = ClosedLayoutLogRetention(
        schedules.sessions,
        children.plans,
        layout_method=children.method,
        enabled=True,
        clock=schedules.clock,
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            restarted, "candidates", lambda *a: pytest.fail("Completed scope was rescanned")
        )
        assert restarted.discover() == 0 and restarted.run_once() == {"state": "idle"}
