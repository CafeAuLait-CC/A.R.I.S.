"""Normal Core metadata exits only behind a completed public closed-prefix proof."""

import hashlib
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text

from aris.apps.composition.progress_log_retention import POLICY, ProgressLogRetention
from aris.apps.ops.weekly_retention import WeeklyRetentionConfig
from aris.core.access.models import User
from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.notifications.models import NotificationOutbox
from aris.core.progress_log_repo import ProgressLogRepository
from aris.core.progress_log_service import ACTION, COMPLETE
from aris.core.relay.models import EventPublication
from aris.core.relay.schemas import EventSelector
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerRetentionReader
from tests.test_closed_ledger_prefix import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared_closed,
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


def closed_progress(verified_week):
    schedules, definition, clock, closed = prepared_closed(verified_week)
    progress = ProgressLogRetention(
        schedules.sessions, closed.plans, enabled=True, clock=schedules.clock
    )
    assert progress.discover() == 0
    assert closed.discover() == 1
    for _ in range(20):
        result = closed.step()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Fixture did not close its real ledger prefix")
    assert progress.discover() == 1
    return schedules, clock, progress


def counts(sessions):
    with sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(m))
            for m in (DomainEvent, OutboxEntry, AuditEntry)
        )


def test_real_closed_prefix_removes_exact_four_event_groups_and_replays_without_ids(
    verified_week, monkeypatch
):
    schedules, clock, progress = closed_progress(verified_week)
    plan, scope, _ = next(iter(progress.pending.values()))
    with schedules.sessions() as db:
        proof = ClosedLedgerRetentionReader().read_in_transaction(db, plan)
        assert proof is not None and proof.fingerprint == scope.source_evidence_fingerprint
        # Current and historical schedules coexist for one node. Discovery skips
        # a different plan only after validating the actual stored prefix.
        current_plan = plan.model_copy(
            update={"plan_id": uuid4(), "definition_fingerprint": "f" * 64}
        )
        assert ClosedLedgerRetentionReader().read_in_transaction(db, current_plan) is None
        for explicit in (
            {"work_id": proof.receipt.work_id},
            {"expected_receipt_fingerprint": proof.receipt.fingerprint},
        ):
            with pytest.raises(DomainError, match="Requested closed prefix plan differs"):
                ClosedLedgerRetentionReader().read_in_transaction(db, current_plan, **explicit)
        assert (
            ClosedLedgerRetentionReader().read_in_transaction(
                db,
                plan,
                work_id=proof.receipt.work_id,
                expected_receipt_fingerprint=proof.receipt.fingerprint,
            )
            == proof
        )
        with pytest.raises(DomainError):
            ClosedLedgerRetentionReader().read_in_transaction(
                db,
                plan,
                work_id=proof.receipt.work_id,
                expected_receipt_fingerprint="f" * 64,
            )
        with pytest.raises(DomainError):
            ClosedLedgerRetentionReader().read_in_transaction(db, plan, work_id=uuid4())
        groups = progress.core.candidates(db, scope)
    assert groups
    config = WeeklyRetentionConfig(
        database_url="sqlite+pysqlite:///fixture", plans=(verified_week[1],)
    )
    assert not config.normal_progress_logs_enabled
    assert "normal_progress_logs_enabled" not in config.model_dump_json()
    with pytest.raises(ValueError):
        WeeklyRetentionConfig.model_validate(
            {**config.model_dump(), "normal_progress_logs_enabled": True}
        )

    mixed = ProgressLogRetention(
        schedules.sessions, (current_plan, plan), enabled=True, clock=schedules.clock
    )
    assert mixed.discover() == 1 and len(mixed.pending) == 1
    assert next(iter(mixed.pending.values()))[:2] == (plan, scope)
    progress = mixed

    def saved_hash():
        with schedules.sessions() as db:
            rows = list(
                db.execute(
                    text(
                        "SELECT snapshot_id,fingerprint,canonical_rollup "
                        "FROM usage_daily_rollups ORDER BY snapshot_id"
                    )
                )
            )
            rows += list(
                db.execute(
                    text(
                        "SELECT id,fingerprint,canonical_result "
                        "FROM weekly_daily_coverage_results ORDER BY id"
                    )
                )
            )
            return hashlib.sha256(repr(rows).encode()).hexdigest()

    protected_saved_hash = saved_hash()
    before = counts(schedules.sessions)
    # A failed deletion after Outbox removal rolls the entire group back.
    engine = schedules.sessions.kw["bind"]

    def fail_after_outbox(conn, cursor, statement, *args):
        if statement.lower().startswith("delete from domain_events"):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Injected progress interruption", 503)

    event.listen(engine, "before_cursor_execute", fail_after_outbox)
    try:
        with pytest.raises(DomainError, match="Injected"):
            with schedules.sessions.begin() as db:
                progress.core.expire(db, scope, groups[:1])
    finally:
        event.remove(engine, "before_cursor_execute", fail_after_outbox)
    assert counts(schedules.sessions) == before
    # Also exercise the public generic batch duplicate path.
    with schedules.sessions.begin() as db:
        assert progress.core.expire(db, scope, groups[:1]) == 1
    with schedules.sessions.begin() as db:
        assert progress.core.expire(db, scope, groups[:1]) == 0
    inventory_calls = []
    inventory = ProgressLogRepository.inventory

    def counted(repo, requested):
        inventory_calls.append(requested.fingerprint)
        return inventory(repo, requested)

    monkeypatch.setattr(ProgressLogRepository, "inventory", counted)
    for _ in range(30):
        result = progress.run_once()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Bounded progress cleanup did not complete")
    after = counts(schedules.sessions)
    assert after[:2] == (before[0] - 4 * len(groups), before[1] - 4 * len(groups))
    assert progress.next_due_at() is None and progress.discover() == 0
    # A restarted worker sees the compact completion receipt, not a new scan.
    restarted = ProgressLogRetention(
        schedules.sessions, progress.plans, enabled=True, clock=schedules.clock
    )
    assert restarted.discover() == 0 and restarted.run_once() == {"state": "idle"}
    with schedules.sessions() as db:
        receipts = list(
            db.scalars(select(AuditEntry).where(AuditEntry.action.in_((ACTION, COMPLETE))))
        )
        assert receipts and all(
            "entry_id" not in r.changes and "targets" not in r.changes for r in receipts
        )
        assert ClosedLedgerRetentionReader().read_in_transaction(db, plan) == proof
    # An idle worker does not rescan merely because the calendar advances.
    clock["now"] += timedelta(days=7)
    assert restarted.discover() == 0
    assert len(inventory_calls) == 1 and saved_hash() == protected_saved_hash
    # A proof moving ahead discards stale in-memory work without claiming completion.
    restarted.pending = {str(scope.id): (plan, scope, None)}
    restarted.available = {str(scope.id): schedules.clock()}
    monkeypatch.setattr(restarted.reader, "read_in_transaction", lambda *args: None)
    assert restarted.run_once() == {"state": "superseded"}
    assert restarted.next_due_at() is None and restarted.failed_count() == 0


@pytest.mark.parametrize(
    "pin", ["subscriber", "published", "publication", "ambiguous_audit", "retry", "notification"]
)
def test_progress_keeps_whole_uncertain_group_and_all_original_context(verified_week, pin):
    schedules, clock, progress = closed_progress(verified_week)
    plan, scope, _ = next(iter(progress.pending.values()))
    with schedules.sessions() as db:
        groups = progress.core.candidates(db, scope)
    assert groups
    group = groups[0]
    original_ids = {str(t.event_id) for t in group.targets}
    with schedules.sessions.begin() as db:
        if pin == "published":
            db.get(OutboxEntry, str(group.targets[0].event_id)).published_at = schedules.clock()
        elif pin == "publication":
            db.add(
                EventPublication(
                    event_id=str(group.targets[0].event_id),
                    event_fingerprint="a" * 64,
                    registry_fingerprint="b" * 64,
                    subscriber_count=1,
                    created_at=schedules.clock(),
                )
            )
        elif pin == "ambiguous_audit":
            original = db.get(AuditEntry, str(group.targets[0].audit_id))
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=original.actor,
                    action=original.action,
                    target=original.target,
                    request_id=original.request_id,
                    recorded_at=original.recorded_at,
                    changes=original.changes,
                )
            )
        elif pin == "notification":
            db.add(
                NotificationOutbox(
                    id=str(uuid4()),
                    event_id=str(group.targets[0].event_id),
                    recipient_user_id=db.scalar(select(User.id).limit(1)),
                    provider="fixture",
                    namespace="fixture",
                    external_id="fixture",
                    template_id="fixture",
                    template_fingerprint="a" * 64,
                    content={},
                    fingerprint="b" * 64,
                    dedupe_sha256="c" * 64,
                    state="queued",
                    request_id="fixture",
                    attempts=0,
                    available_at=schedules.clock(),
                    created_at=schedules.clock(),
                    completed_at=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_attempt_id=None,
                    last_error_code=None,
                )
            )
        elif pin == "retry":
            prior = db.get(DomainEvent, str(group.targets[1].event_id))
            db.add(
                DomainEvent(
                    event_id=str(uuid4()),
                    event_type="lyra.usage.recording_job.retry",
                    event_version=1,
                    aggregate_type=POLICY.job_aggregate,
                    aggregate_id=str(group.job_id),
                    aggregate_version=10,
                    occurred_at=prior.occurred_at,
                    recorded_at=prior.recorded_at,
                    actor=prior.actor,
                    correlation_id=prior.correlation_id,
                    causation_id=str(group.job_id),
                    payload={"attempts": 2, "code": "TEMPORARY"},
                )
            )
    if pin in {"published", "publication", "notification"}:
        # One referenced target must not hide other removable targets in the
        # same bounded public maintenance lookup. The service still keeps the
        # whole four-event group when any one target remains referenced.
        with schedules.sessions() as db:
            targets = tuple(str(t.event_id) for t in group.targets)
            assert ProgressLogRepository(db, POLICY).removable(targets) == set(targets[1:])
    if pin == "subscriber":
        progress.core.subscribers = lambda: (
            EventSelector(event_type=POLICY.primary_type, event_version=1),
        )
    for _ in range(30):
        result = progress.run_once()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    with schedules.sessions() as db:
        assert (
            set(
                db.scalars(
                    select(DomainEvent.event_id).where(DomainEvent.event_id.in_(original_ids))
                )
            )
            == original_ids
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditEntry)
                .where(AuditEntry.id.in_(tuple(str(t.audit_id) for t in group.targets)))
            )
            == 4
        )


@pytest.mark.parametrize(
    "change", ["node", "revision", "fingerprint", "source_plan", "foreign_reference"]
)
def test_progress_rejects_wrong_scope_and_unknown_fk_without_partial_delete(verified_week, change):
    schedules, clock, progress = closed_progress(verified_week)
    plan, scope, _ = next(iter(progress.pending.values()))
    with schedules.sessions() as db:
        groups = progress.core.candidates(db, scope)
    assert groups
    before = counts(schedules.sessions)
    if change == "source_plan":
        other = plan.model_copy(update={"definition_fingerprint": "f" * 64})
        with schedules.sessions() as db, pytest.raises(DomainError):
            ClosedLedgerRetentionReader().read_in_transaction(db, other)
    elif change == "foreign_reference":
        from sqlalchemy.exc import DBAPIError

        with schedules.sessions.begin() as db:
            db.execute(
                text(
                    "CREATE TABLE fixture_progress_ref (id varchar(36) PRIMARY KEY "
                    "REFERENCES domain_events(event_id))"
                )
            )
            db.execute(
                text("INSERT INTO fixture_progress_ref(id) VALUES(:id)"),
                {"id": str(groups[0].primary_event_id)},
            )
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            progress.core.expire(db, scope, groups[:1])
    else:
        wrong_scope = scope
        selected = groups[:1]
        if change == "node":
            wrong_scope = scope.model_copy(update={"aggregate_id": "another-node"})
        elif change == "revision":
            selected = (
                groups[0].model_copy(update={"primary_version": groups[0].primary_version + 1}),
            )
        else:
            first = groups[0].targets[0].model_copy(update={"event_fingerprint": "f" * 64})
            selected = (groups[0].model_copy(update={"targets": (first, *groups[0].targets[1:])}),)
        with schedules.sessions.begin() as db, pytest.raises(DomainError):
            progress.core.expire(db, wrong_scope, selected)
    assert counts(schedules.sessions) == before
    if change == "foreign_reference":
        for expected in ("waiting", "waiting", "failed"):
            result = progress.run_once()
            assert result["state"] == expected, result
            clock["now"] += timedelta(seconds=30)
        assert progress.failed_count() == 1 and progress.next_due_at() is None
        restarted = ProgressLogRetention(
            schedules.sessions, progress.plans, enabled=True, clock=schedules.clock
        )
        assert restarted.discover() == 0 and restarted.failed_count() == 1
        assert restarted.run_once() == {"state": "idle"}
        assert counts(schedules.sessions) == (before[0], before[1], before[2] + 3)


def test_postgresql_progress_cleanup_serializes_with_unexpected_publisher(verified_week):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from aris.core.relay.schemas import ConsumerDefinition
    from aris.core.relay.service import DatabaseEventConsumer, EventRelay
    from tests.test_event_relay import LIMITS

    schedules, clock, progress = closed_progress(verified_week)
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires real Outbox row locks and publication transactions")
    plan, scope, _ = next(iter(progress.pending.values()))
    with schedules.sessions() as db:
        group = progress.core.candidates(db, scope)[0]

    class UnexpectedConsumer(DatabaseEventConsumer):
        definition = ConsumerDefinition(
            consumer_id="fixture.progress",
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
                return progress.core.expire(db, scope, (group,))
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
        ids = tuple(str(t.event_id) for t in group.targets)
        remaining = db.scalar(
            select(func.count()).select_from(DomainEvent).where(DomainEvent.event_id.in_(ids))
        )
        publication = db.get(EventPublication, str(group.primary_event_id))
        assert (removed == 1 and remaining == 0 and publication is None) or (
            removed is None and remaining == 4 and publication is not None
        )
