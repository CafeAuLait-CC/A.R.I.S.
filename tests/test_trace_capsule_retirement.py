"""Named historical source positions expire without changing saved usage authority."""

import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, literal, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.closed_ledger_retention import authoritative_closed_days
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_service import ClosedLedgerMaintenance
from aris.modules.lyra.daily_aggregate_service import DailyAggregateArtifactMaintenance
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.models import UsageDerivation
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_capsule_pins import (
    original_derivation_bound,
    retained_derivation_source_pin,
    retained_derivation_source_queries,
    retired_derivation_bound,
)
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from aris.modules.lyra.trace_capsule_schemas import TraceCapsuleHeader, retire_trace_capsule
from aris.modules.lyra.trace_capsule_service import TraceCapsuleDetailMaintenance
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConsumeContext,
    UsageTraceConsumeRequest,
    canonical_trace,
)
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from tests.test_ledger_operation_retirement import append_future_sampling
from tests.test_segment_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    ready,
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


def closed_capsules(state, monkeypatch, original_recording, *, protected_batches=1):
    # Keep two genuinely newer protected checkpoints. This lets the real source
    # owner retire old positions while retaining its normal head/predecessor.
    for _ in range(protected_batches):
        append_future_sampling(state[0], state[1], state[5], state[4], state[6], monkeypatch)
    records = original_recording[0].evidence.records
    monkeypatch.setattr(records, "clock", lambda: state[5]["now"])
    for _ in range(protected_batches):
        records.consume(
            UsageTraceConsumeContext(request_id="protected-original-consumer"),
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=records.configuration.fingerprint,
                expected_revision=records.position().revision,
                through_seq=records.position().after_seq + 8,
                limit=8,
            ),
        )
    schedules, definition, incoming, producer, clock, segments, _, _ = ready(state)
    for _ in range(8):
        outcome = segments.run_once()
        assert outcome["state"] in {"ready", "completed"}, json.dumps(outcome)
        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Original segment retirement did not complete")
    plans = tuple(
        DerivationRetentionPlan.model_validate(p.model_dump(exclude={"trace"}))
        for p in segments.plans.values()
    )
    aggregates = DailyAggregateArtifactMaintenance(
        schedules.sessions, plans, enabled=True, clock=schedules.clock
    )
    assert aggregates.discover() == 1
    for _ in range(9):
        outcome = aggregates.run_once()
        assert outcome["state"] in {"ready", "completed"}, json.dumps(outcome)
        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Original daily aggregate successors did not complete")
    closed = ClosedLedgerMaintenance(
        schedules.sessions,
        plans,
        {
            definition.id: ActorContext(
                actor_id=definition.calendar.owner_id, request_id="trace-cap"
            )
        },
        enabled=True,
        clock=schedules.clock,
        authoritative_days=lambda db, proof: authoritative_closed_days(
            db, schedules, definition, proof
        ),
    )
    assert closed.discover() == 1
    for _ in range(8):
        outcome = closed.step()
        assert outcome["state"] in {"ready", "completed"}, json.dumps(outcome)
        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Real closed ledger prefix did not complete")
    capsules = TraceCapsuleDetailMaintenance(schedules.sessions, segments.traces, enabled=True)
    return schedules, definition, producer, clock, capsules


def test_real_closed_week_exits_only_unpinned_named_capsules(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, definition, producer, clock, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    report = schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week)
    position = producer.trace.position()
    original_head = producer.trace.exact(position.record_id)
    with schedules.sessions() as db:
        originals = {
            UUID(r.record_id): (r.fingerprint, r.canonical_receipt)
            for r in db.scalars(select(TraceRetirementRow))
        }
        refs = TraceRetirementRepository(db).references(tuple(originals))
    assert capsules.discover() == 1
    pending_due = clock["now"] + timedelta(seconds=120)
    capsules.closed_deadline = lambda: pending_due
    with monkeypatch.context() as patch:
        patch.setattr(capsules.closed, "read_in_transaction", lambda *args, **kwargs: None)
        pending = capsules.run_once()
    assert pending["state"] == "waiting" and pending["reason"] == "WAITING_CLOSED_PREFIX"
    assert capsules.next_due_at() == pending_due
    assert capsules.run_once()["state"] == "idle"
    with schedules.sessions() as db:
        assert db.scalar(select(TraceCapsuleWorkRow.failures)) == 0
    clock["now"] = pending_due
    outputs = []
    work_updates = []
    engine = schedules.sessions.kw["bind"]

    def count_work_updates(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE usage_trace_capsule_work "):
            work_updates.append(statement)

    event.listen(engine, "before_cursor_execute", count_work_updates)
    try:
        for _ in range(8):
            outcome = capsules.run_once()
            outputs.append(outcome)
            assert outcome["state"] in {"ready", "completed", "waiting"}, outcome
            if outcome["state"] in {"completed", "waiting"}:
                break
    finally:
        event.remove(engine, "before_cursor_execute", count_work_updates)
    assert sum(value["retired"] for value in outputs) > 0, outputs
    assert len(work_updates) == 2 * len(outputs)
    with schedules.sessions() as db:
        converted = []
        retained = []
        for row in db.scalars(select(TraceRetirementRow)):
            id = UUID(row.record_id)
            assert row.fingerprint == originals[id][0]
            if row.canonical_receipt.startswith(
                '{"assessment_scope":"retired_trace_capsule_detail"'
            ):
                header = TraceCapsuleHeader.model_validate_json(row.canonical_receipt)
                assert header.fingerprint != row.fingerprint
                assert header.source == refs[id]
                assert "open_runs" not in row.canonical_receipt
                assert "username" not in row.canonical_receipt
                assert "gpu_uuid" not in row.canonical_receipt
                assert UsageTraceRepository(db).source_reference_at(id) == refs[id].source
                with pytest.raises(DomainError) as expired:
                    UsageTraceRepository(db).position_at(id)
                assert expired.value.status == 410
                converted.append(id)
            else:
                assert row.canonical_receipt == originals[id][1]
                retained.append(id)
        assert converted and retained  # Original unposted derivation still pins its source.
    assert producer.trace.position() == position
    assert producer.trace.exact(position.record_id) == original_head
    assert schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week) == report
    assert outputs[-1]["state"] == "waiting"
    assert capsules.next_due_at() > clock["now"] + timedelta(days=1)
    assert capsules.run_once()["state"] == "idle"
    new_head = append_future_sampling(
        schedules, definition, clock, verified_week[4], verified_week[6], monkeypatch
    )
    assert new_head.revision > 0


def test_trace_capsule_empty_migration_roundtrip(database_url, monkeypatch):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    command.downgrade(Config("alembic.ini"), "0088")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))


def test_sql_authority_source_pins_and_atomic_failure_are_enforced(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, definition, _, clock, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    with schedules.sessions() as db:
        work = db.scalar(select(TraceCapsuleWorkRow))
        work_id, receipt_fp = UUID(work.work_id), work.closed_receipt_fingerprint
        ids = tuple(UUID(id) for id in db.scalars(select(TraceRetirementRow.record_id)))
        originals = TraceRetirementRepository(db).get_many(ids)
        old_bodies = tuple(
            db.scalars(
                select(TraceRetirementRow.canonical_receipt).order_by(TraceRetirementRow.record_id)
            )
        )
        pinned = []
        unpinned = []
        for value in originals.values():
            target = (
                pinned
                if retained_derivation_source_pin(
                    db,
                    agent_id=value.plan.source.agent_id,
                    node_id=value.plan.source.node_id,
                    first_seq=value.provenance.before.after_seq + 1,
                    last_seq=value.provenance.position.after_seq,
                )
                else unpinned
            )
            target.append(value)
        assert pinned and unpinned
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET LOCAL enable_seqscan=off"))
            for model, expression, name in (
                (
                    UsageDerivation,
                    original_derivation_bound(db),
                    "ix_trace_capsule_derivation_source",
                ),
                (
                    DerivationRetirementRow,
                    retired_derivation_bound(db),
                    "ix_trace_capsule_retired_derivation_source",
                ),
            ):
                statement = select(model).where(
                    model.node_id == definition.configuration.trace.node_id, expression <= 1000
                )
                if model is UsageDerivation:
                    statement = statement.where(
                        UsageDerivation.agent_id == definition.configuration.trace.agent_id
                    )
                compiled = statement.compile(
                    dialect=db.get_bind().dialect, compile_kwargs={"literal_binds": True}
                )
                query_plan = db.scalar(text("EXPLAIN (FORMAT JSON) " + str(compiled)))
                assert name in json.dumps(query_plan)
            unknown = retained_derivation_source_queries(
                db,
                agent_id=definition.configuration.trace.agent_id,
                node_id=definition.configuration.trace.node_id,
                first_seq=1,
                last_seq=1000,
            )[0].compile(dialect=db.get_bind().dialect)
            prepared = str(unknown)
            arguments = []
            for number, (key, value) in enumerate(unknown.params.items(), 1):
                prepared = prepared.replace("%(" + key + ")s", "$" + str(number))
                arguments.append(
                    str(
                        literal(value).compile(
                            dialect=db.get_bind().dialect,
                            compile_kwargs={"literal_binds": True},
                        )
                    )
                )
            db.execute(text("SET LOCAL plan_cache_mode=force_generic_plan"))
            db.execute(text("PREPARE trace_capsule_unknown AS " + prepared))
            try:
                generic = db.scalar(
                    text(
                        "EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE trace_capsule_unknown("
                        + ",".join(arguments)
                        + ")"
                    )
                )
                assert "ix_trace_capsule_unknown_derivation_source" in json.dumps(generic)
            finally:
                db.execute(text("DEALLOCATE trace_capsule_unknown"))
        with pytest.raises(DomainError) as wrong:
            capsules._proof(db, work_id, "f" * 64)
        assert wrong.value.status == 409

    good = retire_trace_capsule(
        unpinned[0], closed_receipt_fingerprint=receipt_fp, retired_at=clock["now"]
    )
    for path, replacement in (
        (("username",), "must-never-survive"),
        (("closed_receipt_fingerprint",), "f" * 64),
        (("source", "source", "configuration", "consumer_id"), "wrong-consumer"),
        (("source", "source", "revision"), good.source.source.revision + 1),
        (("source", "source", "record_fingerprint"), "f" * 64),
        (("source", "source", "earliest_open_run_seq"), 999999),
        (("source", "source", "source_count"), good.source.source.source_count + 1),
    ):
        body = good.model_dump(mode="json")
        target = body
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = replacement
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            work = db.get(TraceCapsuleWorkRow, str(work_id))
            work.state, work.transient_guard = "running", 1
            db.flush()
            db.execute(
                update(TraceRetirementRow)
                .where(TraceRetirementRow.record_id == str(good.source.source.record_id))
                .values(canonical_receipt=json.dumps(body, sort_keys=True, separators=(",", ":")))
            )
    # Even a correctly bound header cannot erase a retained derivation source.
    blocked = retire_trace_capsule(
        pinned[0], closed_receipt_fingerprint=receipt_fp, retired_at=clock["now"]
    )
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        work = db.get(TraceCapsuleWorkRow, str(work_id))
        work.state, work.transient_guard = "running", 1
        db.flush()
        TraceCapsuleRepository(db).replace(blocked, expected_original=canonical_trace(pinned[0]))
    original_replace = TraceCapsuleRepository.replace

    def fail_after_real_update(self, header, **kwargs):
        original_replace(self, header, **kwargs)
        raise DomainError("RETRYABLE_DATABASE_ERROR", "synthetic interrupted capsule update", 503)

    with monkeypatch.context() as patch:
        patch.setattr(TraceCapsuleRepository, "replace", fail_after_real_update)
        for attempt in range(3):
            result = capsules.run_once()
            assert result["state"] == ("failed" if attempt == 2 else "waiting"), result
            with schedules.sessions() as db:
                assert (
                    tuple(
                        db.scalars(
                            select(TraceRetirementRow.canonical_receipt).order_by(
                                TraceRetirementRow.record_id
                            )
                        )
                    )
                    == old_bodies
                )
                row = db.get(TraceCapsuleWorkRow, str(work_id))
                assert (
                    row.retired_count == 0
                    and row.after_revision == 0
                    and row.transient_guard is None
                )
            if attempt < 2:
                clock["now"] += timedelta(seconds=30)
    assert capsules.next_due_at() is None
    with schedules.sessions() as db:
        stamp = utc(db.get(TraceCapsuleWorkRow, str(work_id)).updated_at)
    wakes = []
    capsules.wakeup = lambda db, plan_id: wakes.append(plan_id)
    with pytest.raises(DomainError):
        capsules.retry(work_id, stamp - timedelta(microseconds=1))
    assert not wakes
    capsules.retry(work_id, stamp)
    assert wakes == [str(definition.id)]
    assert capsules.run_once()["retired"] > 0
    capsules.closed_deadline = lambda: None
    with monkeypatch.context() as patch:
        patch.setattr(capsules.closed, "read_in_transaction", lambda *args, **kwargs: None)
        pending = capsules.run_once()
    assert pending["reason"] == "WAITING_CLOSED_PREFIX"
    assert capsules.next_due_at() > clock["now"] + timedelta(days=1)
    with schedules.sessions() as db:
        assert db.get(TraceCapsuleWorkRow, str(work_id)).failures == 0


def test_postgresql_pending_source_registration_blocks_detail_exit_without_deadlock(
    verified_week, monkeypatch, on_time_weekly_recording
):
    from concurrent.futures import ThreadPoolExecutor

    from aris.modules.lyra.retention_capture_service import protect_pending_recording_in_transaction

    if verified_week[0].sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL shared source-registration/maintenance gate")
    schedules, _, _, clock, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    with schedules.sessions() as db:
        original_bodies = tuple(
            db.scalars(
                select(TraceRetirementRow.canonical_receipt).order_by(TraceRetirementRow.record_id)
            )
        )
    with schedules.sessions.begin() as registering, ThreadPoolExecutor(max_workers=1) as pool:
        protect_pending_recording_in_transaction(registering)
        # Four real lock collisions must not exhaust the three-failure budget.
        for _ in range(4):
            due = clock["now"] + timedelta(seconds=30)
            result = pool.submit(capsules.run_once).result(timeout=3)
            assert result["state"] == "waiting"
            assert result["reason"] == "WAITING_RECORDING_REGISTRATION"
            assert result["retired"] == 0
            assert capsules.next_due_at() == due
            with schedules.sessions() as db:
                row = db.scalar(select(TraceCapsuleWorkRow))
                assert row.failures == row.after_revision == row.retired_count == 0
                assert row.removed_bytes == 0 and row.transient_guard is None
                assert (
                    tuple(
                        db.scalars(
                            select(TraceRetirementRow.canonical_receipt).order_by(
                                TraceRetirementRow.record_id
                            )
                        )
                    )
                    == original_bodies
                )
            assert capsules.run_once()["state"] == "idle"
            clock["now"] = due
    assert capsules.run_once()["retired"] > 0
