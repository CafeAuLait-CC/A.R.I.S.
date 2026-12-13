"""Original prepared pairs need positive H closure and retain every upstream parent."""

import json
import os
from datetime import date, timedelta
from time import monotonic, sleep
from uuid import NAMESPACE_URL, UUID, uuid5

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
        page = owner.reader.work_page(db)
        assert len(page) == 1 and owner.reader.work_page(db, page[0]) == ()
        assert owner.reader.work_page(db, (page[0][0] - timedelta(days=1), page[0][1])) == page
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

    def advanced(db, work_id, *, now):
        raise DomainError("PROGRESS_PREFIX_CHANGED", "real source advanced", 409)

    with monkeypatch.context() as patch:
        patch.setattr(owner.reader, "snapshot_in_transaction", advanced)
        assert owner.run_once()["state"] == "superseded"
    assert owner.scan_epoch is None and owner.discovery_more and not owner.pending
    # No H metadata change is necessary after explicit authority invalidation.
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
            owner.reader.work_page(db)[0][1],
            now=clock["now"],
        )
        assert snapshot is not None
        # Pure cache-token contract: altered head metadata is NOT authority.
        moved = snapshot.model_copy(
            update={
                "proof": snapshot.proof.model_copy(
                    update={
                        "boundary": snapshot.proof.boundary.model_copy(
                            update={"fingerprint": "f" * 64}
                        )
                    }
                )
            }
        )
        assert moved != snapshot and moved.fingerprint == snapshot.fingerprint
        assert owner._scope(moved) == owner._scope(snapshot)
        assert (
            snapshot.model_copy(update={"retired_count": snapshot.retired_count + 1}).fingerprint
            != snapshot.fingerprint
        )
        assert (
            snapshot.model_copy(update={"removed_bytes": snapshot.removed_bytes + 1}).fingerprint
            != snapshot.fingerprint
        )
        assert (
            snapshot.model_copy(
                update={"proof": snapshot.proof.model_copy(update={"work_fingerprint": "f" * 64})}
            ).fingerprint
            != snapshot.fingerprint
        )
        with pytest.raises(DomainError) as not_authority:
            owner.reader.disposed_preparations_in_transaction(
                db, moved, tuple(expired)[:1], now=clock["now"]
            )
        assert not_authority.value.code == "PROGRESS_PREFIX_CHANGED"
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
        groups = owner._candidates(db, snapshot, scope).groups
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
    with pytest.raises(DomainError, match="scope changed"):
        owner.retry_work(snapshot.proof.receipt.work_id, "0" * 64)
    recovered = owner.retry_work(snapshot.proof.receipt.work_id, scope.fingerprint)
    owner.retry_notified()
    assert owner.discover() == 1 and str(recovered.id) in owner.pending
    outcome = owner.run_once()
    assert outcome == {"state": "completed", "groups": 0, "rows": 0}
    with schedules.sessions() as db:
        assert owner.core.failure_count(db, scope) == 3
        assert not owner.core.completed(db, scope)
        assert owner.core.completed(db, recovered)
        assert db.get(DomainEvent, target) is not None


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="Native publisher race and real32 client budget",
)
@pytest.mark.parametrize("partition_recording", [860], indirect=True)
@pytest.mark.parametrize("source_weekly_recording", [{"receipt_seconds": 14000}], indirect=True)
@pytest.mark.parametrize(
    "on_time_weekly_recording",
    [{"source_limit": 8, "pump_ticks": 384, "advance_clock": True}],
    indirect=True,
)
@pytest.mark.parametrize(
    "verified_week",
    [
        {
            "seed_received_seconds": 14000,
            "health_scan_ticks": 32,
            "prefix_proofs_per_tick": 8,
            "weekly_ticks": 512,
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
    from tests.progress_log_gate_checks import source_gate_yields_without_spending_failures

    source_gate_yields_without_spending_failures(owner, key, clock, monkeypatch)
    # The first inventory has its own original10s transaction, just like writes.
    # Exercise real source IDs across128, with real Core reads at100ms/SQL.
    from aris.core.commands.budgets import transaction_budget

    engine = schedules.sessions.kw["bind"]
    inventory_calls = []
    target_pages = []
    original_facts = owner.core.facts

    def facts(db, scope, *, ids=None):
        target_pages.append(len(ids))
        return original_facts(db, scope, ids=ids)

    def inventory_delay(conn, cursor, statement, parameters, context, executemany):
        inventory_calls.append(statement)
        sleep(0.1)

    with monkeypatch.context() as patch:
        patch.setattr(owner.core, "facts", facts)
        event.listen(engine, "before_cursor_execute", inventory_delay)
        began = monotonic()
        try:
            with schedules.sessions() as db:
                transaction_budget(db, 1000, 2000, 10000)
                assert (
                    owner.reader.snapshot_in_transaction(
                        db, snapshot.proof.receipt.work_id, now=clock["now"]
                    )
                    == snapshot
                )
                page = owner._candidates(db, snapshot, scope)
            assert page.more and page.scanned == 128 and page.after is not None
            with schedules.sessions() as db:
                transaction_budget(db, 1000, 2000, 10000)
                tail = owner._candidates(
                    db, snapshot, scope, after=page.after, scanned=page.scanned
                )
            assert not tail.more and tail.scanned > page.scanned
            assert not (
                {g.primary.event.event_id for g in page.groups}
                & {g.primary.event.event_id for g in tail.groups}
            )
            groups = page.groups + tail.groups
            inventory_seconds = monotonic() - began
        finally:
            event.remove(engine, "before_cursor_execute", inventory_delay)
    assert (
        len(groups) > 128
        and len(target_pages) >= 2
        and max(target_pages) <= 256
        and inventory_seconds < 10
    )
    record_property(
        "prepared_inventory_100ms",
        json.dumps(
            {
                "sources": len(groups),
                "target_pages": target_pages,
                "sql": len(inventory_calls),
                "seconds": inventory_seconds,
                "transaction_budget_ms": 10000,
            }
        ),
    )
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
        assert owner.failures[key] == 2  # Core row locking is still a real bounded failure.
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

    # An empty Core page is not an exhausted source scope. This negative
    # inventory hint authorizes no deletion and keeps the real next page due.
    restarted = service(schedules, clock, capsules)
    assert restarted.discover() == 1
    with monkeypatch.context() as patch:
        patch.setattr(restarted.core, "facts", lambda *args, **kwargs: ((), frozenset()))
        assert restarted.run_once() == {"state": "ready", "groups": 0, "rows": 0}
    assert key in restarted.inventory_more
    with schedules.sessions() as db:
        assert not owner.core.completed(db, scope)
    restarted = service(schedules, clock, capsules)
    assert restarted.discover() == 1  # RAM page hints were lost, source proof was not.
    removed = 0
    for _ in range(32):
        outcome = restarted.run_once()
        assert outcome["state"] in {"ready", "completed"}, outcome
        removed += outcome["groups"]
        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Restarted prepared source pages did not finish")
    assert removed > 0 and not restarted.inventory_cursor and not restarted.inventory_more
    with schedules.sessions() as db:
        assert owner.core.completed(db, scope)
        assert owner.core.failure_count(db, scope) == 2
        assert db.get(DomainEvent, target) is not None


def test_prepared_discovery65_metadata_pages_idle_and_no_starvation(verified_week, monkeypatch):
    schedules = verified_week[0]
    owner = PreparedLogRetention(schedules.sessions, (), enabled=True, clock=schedules.clock)
    hints = tuple(
        (
            date(2024, 1, 1) + timedelta(weeks=i),
            uuid5(NAMESPACE_URL, "prepared-work-hint/" + str(i)),
        )
        for i in range(65)
    )
    epoch = ["first"]
    visited = []
    pages = []

    def page(db, after=None):
        pages.append(after)
        return tuple(item for item in hints if after is None or item > after)[:2]

    def unavailable(db, id, *, now):
        visited.append(id)
        if id == hints[17][1]:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "bounded ancestry is unavailable", 503)
        return None  # Metadata is never positive authority; nothing may be retired.

    monkeypatch.setattr(owner.reader, "discovery_epoch", lambda db, *, now: epoch[0])
    monkeypatch.setattr(owner.reader, "work_page", page)
    monkeypatch.setattr(owner.reader, "snapshot_in_transaction", unavailable)
    for turn in range(33):
        assert owner.discover() == 0
        if turn == 3:
            epoch[0] = "second"  # Do not rewind an active first scan.
    assert visited == [id for _, id in hints] and owner.discovery_more
    assert owner.discovery_blocked_count == 1
    assert owner.discovery_attention_reason == "USAGE_SOURCE_TOO_LARGE"
    assert owner.run_once()["state"] == "idle" and not owner.pending
    for _ in range(33):
        assert owner.discover() == 0
    assert visited == [id for _, id in hints] * 2 and not owner.discovery_more
    previous = len(pages)
    for _ in range(4):
        assert owner.discover() == 0 and not owner.discovery_more
    assert len(pages) == previous  # Idle does one scalar epoch hint, no historical scan.
    owner.retry_notified()
    for turn in range(33):
        owner.discover()
        if turn == 3:
            owner.retry_notified()  # A notification during a scan must not be lost.
    assert owner.discovery_more
    for _ in range(33):
        owner.discover()
    assert not owner.discovery_more and len(visited) == 65 * 4
    previous = len(pages)
    assert owner.discover() == 0 and len(pages) == previous
    assert owner.discovery_blocked_count == 1 and not owner.pending
    restarted = PreparedLogRetention(schedules.sessions, (), enabled=True, clock=schedules.clock)
    monkeypatch.setattr(restarted.reader, "discovery_epoch", lambda db, *, now: epoch[0])
    monkeypatch.setattr(restarted.reader, "work_page", page)
    monkeypatch.setattr(restarted.reader, "snapshot_in_transaction", unavailable)
    assert restarted.discover() == 0 and restarted.discovery_more
    epoch[0] = "third"

    def corrupt(db, id, *, now):
        raise DomainError("CONFLICT", "actual source differs", 409)

    monkeypatch.setattr(owner.reader, "snapshot_in_transaction", corrupt)
    with pytest.raises(DomainError) as unexpected:
        owner.discover()
    assert unexpected.value.code == "CONFLICT"  # Only the proved size-budget case is pinned.
