"""Original prepared pairs need positive H closure and retain every upstream parent."""

import json
import os
from datetime import timedelta
from time import monotonic, sleep
from uuid import UUID

import pytest
from sqlalchemy import event, select, text

from aris.apps.composition.prepared_log_retention import PRIMARY, PreparedLogRetention
from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import ChildLogPolicy
from aris.core.child_log_service import ACTION
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.pipeline_retirement_service import PipelineBatchRowMaintenance
from tests.test_ledger_operation_retirement import append_future_sampling
from tests.test_pipeline_batch_retirement import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared,
    source_weekly_recording,
    verified_week,
)
from tests.test_trace_capsule_retirement import CONTEXT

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


def finish_rows(schedules, capsules):
    owner = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    assert owner.discover() == 1
    for _ in range(64):
        value = owner.run_once()
        assert value["state"] in {"ready", "waiting"}, value
        if value["state"] == "waiting":
            break
    else:
        pytest.fail("Real H did not reach its pinned boundary")
    return owner


def service(schedules, clock, capsules):
    return PreparedLogRetention(
        schedules.sessions, tuple(capsules.plans.values()), enabled=True, clock=lambda: clock["now"]
    )


def test_prepared_exit_original_pairs_compact_receipts_and_future_scope(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, definition, _, clock, capsules, _, _, expired = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    old = ChildLogPolicy(
        primary_type="one",
        parent_types=("two",),
        anchor_type="three",
        exception_types=("four",),
        context_fingerprint="0" * 64,
    )
    assert (
        old.model_dump_json()
        == '{"primary_type":"one","context_fingerprint":"'
        + ("0" * 64)
        + '","parent_types":["two"],"anchor_type":"three","exception_types":["four"]}'
    )
    off = PreparedLogRetention(
        schedules.sessions, tuple(capsules.plans.values()), clock=lambda: clock["now"]
    )
    assert off.discover() == 0 and off.run_once()["state"] == "idle" and off.next_due_at() is None
    owner = service(schedules, clock, capsules)
    assert owner.discover() == 0  # Missing actual pipeline retirement is not disposal.
    finish_rows(schedules, capsules)
    with schedules.sessions() as db:
        before = {
            e.event_id: e.payload
            for e in db.scalars(select(DomainEvent).where(DomainEvent.event_type != PRIMARY))
        }
        primary = {
            e.event_id: e.aggregate_id
            for e in db.scalars(select(DomainEvent).where(DomainEvent.event_type == PRIMARY))
        }
    saved = schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week)
    assert owner.discover() == 1
    value = owner.run_once()
    assert value["state"] == "completed" and value["groups"] == len(expired), value
    with schedules.sessions() as db:
        remaining = set(
            db.scalars(select(DomainEvent.event_id).where(DomainEvent.event_type == PRIMARY))
        )
        assert {primary[id] for id in set(primary) - remaining} == {str(id) for id in expired}
        assert {
            e.event_id: e.payload
            for e in db.scalars(select(DomainEvent).where(DomainEvent.event_type != PRIMARY))
        } == before
        receipts = list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))
        assert len(receipts) == 1 and receipts[0].changes["receipt_mode"] == "compact_normal_pairs"
        assert "version_receipt" not in receipts[0].changes
        assert all(str(id) not in json.dumps(receipts[0].changes) for id in expired)
    assert owner.run_once()["state"] == "idle" and owner.next_due_at() is None
    restarted = service(schedules, clock, capsules)
    assert restarted.discover() == 0
    assert schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week) == saved
    new_head = append_future_sampling(
        schedules, definition, clock, verified_week[4], verified_week[6], monkeypatch
    )
    assert new_head.revision > 0
    # The source header remains public and corrupt/missing membership cannot authorize another ID.
    with schedules.sessions() as db:
        snapshot = owner.reader.snapshot_in_transaction(
            db,
            next(iter(capsules.plans.keys())) if False else next(iter(owner.reader.work_ids(db))),
            now=clock["now"],
        )
        assert snapshot is not None
        assert (
            owner.reader.disposed_preparations_in_transaction(
                db, snapshot, (UUID("00000000-0000-0000-0000-000000000001"),), now=clock["now"]
            )
            == {}
        )
        with pytest.raises(DomainError):
            owner.reader.disposed_preparations_in_transaction(
                db,
                snapshot.model_copy(update={"removed_bytes": snapshot.removed_bytes + 1}),
                tuple(expired)[:1],
                now=clock["now"],
            )
        db.rollback()


def test_prepared_published_fk_rollback_and_finite_failure(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, _, _, clock, capsules, _, _, expired = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    finish_rows(schedules, capsules)
    owner = service(schedules, clock, capsules)
    assert owner.discover() == 1
    with schedules.sessions() as db:
        key = next(iter(owner.pending))
        snapshot, scope, _ = owner.pending[key]
        groups = owner._candidates(db, snapshot, scope)
        assert groups
        candidates = owner.core.removable_groups(db, groups)
        assert candidates
    target = str(candidates[0].primary.event.event_id)
    audit_id = str(candidates[0].primary.audit.id)
    engine = schedules.sessions.kw["bind"]
    with engine.begin() as db:
        db.execute(
            text(
                "CREATE TABLE prepared_foreign_pin (event_id VARCHAR(36) PRIMARY KEY "
                "REFERENCES domain_events(event_id))"
            )
        )
        db.execute(text("INSERT INTO prepared_foreign_pin(event_id) VALUES (:id)"), {"id": target})
    for expected in ("waiting", "waiting", "failed"):
        value = owner.run_once()
        assert value["state"] == expected, value
        clock["now"] += timedelta(seconds=30)
    with schedules.sessions() as db:
        assert db.get(DomainEvent, target) is not None and db.get(AuditEntry, audit_id) is not None
        assert not list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))
    assert owner.failed_count() == 1 and owner.next_due_at() is None
    with engine.begin() as db:
        db.execute(text("DROP TABLE prepared_foreign_pin"))
    # A published original must be filtered before domain closure; never clear publication.
    with schedules.sessions.begin() as db:
        db.get(OutboxEntry, target).published_at = clock["now"]
    with schedules.sessions() as db:
        assert owner.core.removable_groups(db, candidates) == ()


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="Native publisher race and real32 client budget",
)
@pytest.mark.parametrize("partition_recording", [430], indirect=True)
@pytest.mark.parametrize("source_weekly_recording", [{"receipt_seconds": 7000}], indirect=True)
@pytest.mark.parametrize(
    "on_time_weekly_recording",
    [{"source_limit": 8, "pump_ticks": 192, "advance_clock": True}],
    indirect=True,
)
@pytest.mark.parametrize(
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
def test_postgresql_prepared32_publisher_and_100ms_budget(
    verified_week,
    monkeypatch,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    record_property,
):
    from concurrent.futures import ThreadPoolExecutor

    from tests.trace_capsule_budget_fixture import closed_budget_capsules

    schedules, _, _, clock, capsules = closed_budget_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    for _ in range(64):
        v = capsules.run_once()
        assert v["state"] in {"ready", "waiting"}, v
        if v["state"] == "waiting":
            break
    finish_rows(schedules, capsules)
    owner = service(schedules, clock, capsules)
    assert owner.discover() == 1
    key = next(iter(owner.pending))
    snapshot, scope, _ = owner.pending[key]
    with schedules.sessions() as db:
        groups = owner._candidates(db, snapshot, scope)
    assert len(groups) >= 64
    owner.pending[key] = (snapshot, scope, groups)
    # The real publisher locks Outbox first; retirement cannot race a publication.
    pinned = groups[0]
    target = str(pinned.primary.event.event_id)
    with schedules.sessions.begin() as publishing, ThreadPoolExecutor(max_workers=1) as pool:
        publishing.execute(
            select(OutboxEntry).where(OutboxEntry.event_id == target).with_for_update()
        ).scalar_one()
        future = pool.submit(owner.run_once)
        value = future.result(timeout=4)
        assert value["state"] == "waiting", value
        publishing.get(OutboxEntry, target).published_at = clock["now"]
    clock["now"] += timedelta(seconds=30)
    # The existing Core guard conservatively pins the whole batch containing
    # this publication. Verify that contract, then time the next actual32.
    pinned_batch = owner.run_once()
    assert pinned_batch["state"] == "ready" and pinned_batch["groups"] == 0
    calls = []
    commits = []
    engine = schedules.sessions.kw["bind"]

    def delay(conn, cursor, statement, parameters, context, executemany):
        calls.append(statement)
        sleep(0.1)

    def commit_delay(conn):
        commits.append(1)
        sleep(0.1)

    event.listen(engine, "before_cursor_execute", delay)
    event.listen(engine, "commit", commit_delay)
    started = monotonic()
    try:
        value = owner.run_once()
        elapsed = monotonic() - started
    finally:
        event.remove(engine, "before_cursor_execute", delay)
        event.remove(engine, "commit", commit_delay)
    assert value["state"] == "ready" and value["groups"] == 32 and elapsed < 10, value
    record_property(
        "prepared_batch_100ms",
        json.dumps({"groups": 32, "sql": len(calls), "commits": len(commits), "seconds": elapsed}),
    )
    with schedules.sessions() as db:
        assert db.get(DomainEvent, target) is not None
