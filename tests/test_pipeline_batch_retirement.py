"""Prepared source leaves expire without inventing a successful historical replay."""

import json
import os
from datetime import timedelta
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.ledger_schemas import UsagePostingContext
from aris.modules.lyra.models import UsageRecordingPipelineBatchRow
from aris.modules.lyra.pipeline_retirement_models import PipelineRetirementWorkRow
from aris.modules.lyra.pipeline_retirement_repo import PipelineRetirementRepository
from aris.modules.lyra.pipeline_retirement_service import PipelineBatchRowMaintenance
from aris.modules.lyra.recording_pipeline_repo import RecordingPipelineRepository
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from tests.test_ledger_operation_retirement import append_future_sampling
from tests.test_trace_capsule_retirement import (
    CONTEXT,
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


def prepared(state, monkeypatch, recording):
    schedules, definition, producer, clock, capsules = closed_capsules(
        state, monkeypatch, recording
    )
    with schedules.sessions() as db:
        old_rows = {
            UUID(row.id): {c.name: getattr(row, c.name) for c in row.__table__.c}
            for row in db.scalars(select(UsageRecordingPipelineBatchRow))
        }
        old_batches = {
            id: RecordingPipelineRepository(db).get(id, mode="stable") for id in old_rows
        }
    assert capsules.discover() == 1
    for _ in range(8):
        value = capsules.run_once()
        assert value["state"] in {"ready", "completed", "waiting"}, value
        if value["state"] in {"completed", "waiting"}:
            break
    else:
        pytest.fail("Genuine source detail exit did not reach its boundary")
    with schedules.sessions() as db:
        ids = tuple(UUID(id) for id in db.scalars(select(TraceRetirementRow.record_id)))
        expired = TraceRetirementRepository(db).detail_headers(ids)
    assert expired and set(old_rows) - set(expired)
    return schedules, definition, producer, clock, capsules, old_rows, old_batches, expired


def rows(sessions):
    with sessions() as db:
        return {
            row.id: tuple(getattr(row, c.name) for c in row.__table__.c)
            for row in db.scalars(select(UsageRecordingPipelineBatchRow))
        }


def test_pipeline_leaf_exit_preserves_summaries_and_explicit_expiry(
    verified_week, monkeypatch, on_time_weekly_recording, database_url
):
    schedules, definition, producer, clock, capsules, original, batches, expired = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    before = rows(schedules.sessions)
    saved = schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week)
    # A real nonempty0090 upgrade keeps original source preparations intact.
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    command.downgrade(Config("alembic.ini"), "0090")
    assert rows(schedules.sessions) == before
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    assert rows(schedules.sessions) == before
    off = PipelineBatchRowMaintenance(schedules.sessions, capsules)
    assert off.discover() == 0 and off.run_once()["state"] == "idle" and off.next_due_at() is None
    maintenance = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    assert maintenance.discover() == 1
    out = []
    for _ in range(8):
        outcome = maintenance.run_once()
        out.append(outcome)
        assert outcome["state"] in {"ready", "waiting", "completed"}, outcome
        if outcome["state"] in {"waiting", "completed"}:
            break
    assert sum(v["retired"] for v in out) == len(expired)
    assert out[-1]["state"] == "waiting" and out[-1]["reason"] == "WAITING_TRACE_CAPSULE_DETAIL"
    after = rows(schedules.sessions)
    assert set(before) - set(after) == {str(id) for id in expired}
    assert all(after[id] == before[id] for id in after)
    with schedules.sessions() as db:
        work = db.scalar(select(PipelineRetirementWorkRow))
        count, length = PipelineRetirementRepository(db).totals(UUID(work.work_id))
        assert work.retired_count == work.original_count - count == len(expired)
        assert (
            work.removed_bytes
            == work.original_bytes - length
            == sum(
                sum(
                    len(str(original[id][key]).encode())
                    for key in (
                        "id",
                        "event_id",
                        "consumer_id",
                        "attestation_id",
                        "segment_set_id",
                        "canonical_batch",
                        "fingerprint",
                    )
                )
                for id in expired
            )
        )
        assert work.transient_guard is None and work.failures == 0
        for id in expired:
            with pytest.raises(DomainError) as gone:
                RecordingPipelineRepository(db).get(id, mode="stable")
            assert gone.value.status == 410 and "daily or weekly summary" in gone.value.message
        assert RecordingPipelineRepository(db).get(uuid4(), mode="stable") is None
    for id in expired:
        with pytest.raises(DomainError) as gone:
            producer.exact(id)
        assert gone.value.status == 410
        with pytest.raises(DomainError) as replay:
            producer.consume(
                UsagePostingContext(request_id="expired-pipeline-replay"), batches[id].request
            )
        assert replay.value.status == 410
        # The database independently refuses resurrection after physical deletion.
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(insert(UsageRecordingPipelineBatchRow).values(**original[id]))
    with pytest.raises(DomainError) as missing:
        producer.exact(uuid4())
    assert missing.value.status == 404
    original_headers = TraceRetirementRepository.detail_headers

    def unavailable_header(self, ids):
        if any(id in expired for id in ids):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Stored source header is inconsistent", 503)
        return original_headers(self, ids)

    with monkeypatch.context() as patch:
        patch.setattr(TraceRetirementRepository, "detail_headers", unavailable_header)
        with schedules.sessions() as db, pytest.raises(DomainError) as corrupt:
            RecordingPipelineRepository(db).get(next(iter(expired)), mode="stable")
        assert corrupt.value.status == 503
    assert schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week) == saved
    assert maintenance.next_due_at() > clock["now"] + timedelta(days=1)
    assert maintenance.run_once()["state"] == "idle"
    new_head = append_future_sampling(
        schedules, definition, clock, verified_week[4], verified_week[6], monkeypatch
    )
    assert new_head.revision > 0
    with pytest.raises(RuntimeError, match="cannot be restored"):
        command.downgrade(Config("alembic.ini"), "0090")


def test_pipeline_sql_scope_fk_and_three_failures_remain_atomic(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, _, _, clock, capsules, _, _, expired = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    owner = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    work_id = next(iter(expired.values())).source.work_id
    with schedules.sessions() as db:
        cap = TraceCapsuleRepository(db).work(work_id)
        _, proof = capsules._proof(db, work_id)
        count, length = PipelineRetirementRepository(db).totals(work_id)
        initial = dict(
            work_id=str(work_id),
            transient_guard=None,
            scope_fingerprint=cap.scope_fingerprint,
            canonical_scope=cap.canonical_scope,
            source_work_fingerprint=proof.work_fingerprint,
            closed_receipt_fingerprint=cap.closed_receipt_fingerprint,
            original_count=count,
            original_bytes=length,
            state="ready",
            failures=0,
            after_revision=0,
            retired_count=0,
            removed_bytes=0,
            created_at=clock["now"],
            updated_at=clock["now"],
            available_at=clock["now"],
            reason=None,
        )
    wrong_scope = json.loads(initial["canonical_scope"])
    wrong_scope["source"]["node_id"] = "wrong-source"
    for changes in (
        {"original_count": count + 1},
        {"original_bytes": length + 1},
        {"source_work_fingerprint": "f" * 64},
        {"closed_receipt_fingerprint": "f" * 64},
        {"canonical_scope": json.dumps(wrong_scope, sort_keys=True, separators=(",", ":"))},
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.add(PipelineRetirementWorkRow(**(initial | changes)))
            db.flush()
    assert owner.discover() == 1
    before = rows(schedules.sessions)
    with schedules.sessions() as db:
        work = db.scalar(select(PipelineRetirementWorkRow))
        work_id = UUID(work.work_id)
        pinned = next(id for id in before if UUID(id) not in expired)
    for field, value in (
        ("original_count", 9999),
        ("original_bytes", 99999999),
        ("source_work_fingerprint", "f" * 64),
        ("closed_receipt_fingerprint", "f" * 64),
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(update(PipelineRetirementWorkRow).values({field: value}))
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        row = db.get(PipelineRetirementWorkRow, str(work_id))
        row.state, row.transient_guard = "running", 1
        db.flush()
        PipelineRetirementRepository(db).delete((UUID(pinned),))
    deleted_inside = False
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        row = db.get(PipelineRetirementWorkRow, str(work_id))
        source_plan = capsules.plans[next(iter(capsules.plans))]
        UsageTraceRepository(db).lock("consumer", source_plan.trace.consumer_id)
        RetentionRepository(db).lock_pending_sources(shared=False)
        row.state, row.transient_guard = "running", 1
        db.flush()
        # Even a valid mutation cannot commit with an outstanding owned guard.
        PipelineRetirementRepository(db).delete((next(iter(expired)),))
        assert db.get(UsageRecordingPipelineBatchRow, str(next(iter(expired)))) is None
        deleted_inside = True
    assert deleted_inside  # The actual commit guard, not an earlier rejection, rolled back.
    if schedules.sessions.kw["bind"].dialect.name == "postgresql":
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            row = db.get(PipelineRetirementWorkRow, str(work_id))
            row.state, row.transient_guard = "running", 1
            db.flush()
            PipelineRetirementRepository(db).delete((next(iter(expired)),))
    target = next(iter(expired))
    with schedules.sessions.begin() as db:
        db.execute(
            text(
                "CREATE TABLE pipeline_external_pin (id VARCHAR(36) PRIMARY KEY "
                "REFERENCES usage_pipeline_batches(id))"
            )
        )
        db.execute(text("INSERT INTO pipeline_external_pin(id) VALUES (:id)"), {"id": str(target)})
    first = owner.run_once()
    assert first["state"] == "waiting" and first["retired"] == 0
    assert rows(schedules.sessions) == before
    with schedules.sessions.begin() as db:
        db.execute(text("DROP TABLE pipeline_external_pin"))
    clock["now"] += timedelta(seconds=30)
    original_delete = PipelineRetirementRepository.delete

    def interrupt(self, ids):
        original_delete(self, ids)
        raise DomainError("RETRYABLE_DATABASE_ERROR", "synthetic pipeline interruption", 503)

    with monkeypatch.context() as patch:
        patch.setattr(PipelineRetirementRepository, "delete", interrupt)
        for expected in ("waiting", "failed"):
            outcome = owner.run_once()
            assert outcome["state"] == expected, outcome
            assert rows(schedules.sessions) == before
            clock["now"] += timedelta(seconds=30)
    assert owner.next_due_at() is None
    with schedules.sessions() as db:
        work = db.get(PipelineRetirementWorkRow, str(work_id))
        assert work.failures == 3 and work.retired_count == work.after_revision == 0
        stamp = utc(work.updated_at)
    with pytest.raises(DomainError):
        owner.retry(work_id, stamp - timedelta(microseconds=1))
    owner.retry(work_id, stamp)
    assert owner.run_once()["retired"] > 0


def test_postgresql_pipeline_registration_wait_releases_without_consuming_failures(
    verified_week, monkeypatch, on_time_weekly_recording
):
    from concurrent.futures import ThreadPoolExecutor

    from aris.modules.lyra.retention_capture_service import protect_pending_recording_in_transaction

    if verified_week[0].sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Real PostgreSQL shared registration gate")
    schedules, _, _, clock, capsules, _, _, _ = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    owner = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    assert owner.discover() == 1
    before = rows(schedules.sessions)
    with schedules.sessions.begin() as registering, ThreadPoolExecutor(max_workers=1) as pool:
        protect_pending_recording_in_transaction(registering)
        for _ in range(4):
            value = pool.submit(owner.run_once).result(timeout=3)
            assert (
                value["state"] == "waiting" and value["reason"] == "WAITING_RECORDING_REGISTRATION"
            )
            assert rows(schedules.sessions) == before
            with schedules.sessions() as db:
                work = db.scalar(select(PipelineRetirementWorkRow))
                assert work.failures == work.after_revision == work.retired_count == 0
            assert owner.run_once()["state"] == "idle"
            clock["now"] += timedelta(seconds=30)
    assert owner.run_once()["retired"] > 0


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="Native generic-plan and client latency contract",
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
def test_postgresql_real16_pipeline_exit_with_100ms_roundtrips(
    verified_week,
    monkeypatch,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    record_property,
):
    from tests.trace_capsule_budget_fixture import closed_budget_capsules

    schedules, _, _, _, capsules = closed_budget_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    for _ in range(32):
        value = capsules.run_once()
        assert value["state"] in {"ready", "waiting"}, value
        if value["state"] == "waiting":
            break
    else:
        pytest.fail("Real source predecessor did not reach its pin boundary")
    owner = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    assert owner.discover() == 1
    engine = schedules.sessions.kw["bind"]
    with schedules.sessions() as db:
        old_mode = db.scalar(text("SHOW plan_cache_mode"))
        db.execute(text("SELECT set_config('plan_cache_mode','force_generic_plan',false)"))
        db.commit()
        delete_guard = db.scalar(
            text("SELECT pg_get_functiondef('aris_pipeline_batches_immutable()'::regprocedure)")
        )
        assert "sum(" not in delete_guard.lower() and "count(*)" not in delete_guard.lower()
    # Six real work-update calls warm the generic trigger plan; no fabricated IDs.
    for _ in range(3):
        assert owner.run_once()["retired"] == 16
    calls, commits = [], []

    def latency(conn, cursor, statement, parameters, context, executemany):
        calls.append(statement)
        sleep(0.1)

    def commit_latency(conn):
        commits.append(1)
        sleep(0.1)

    event.listen(engine, "before_cursor_execute", latency)
    event.listen(engine, "commit", commit_latency)
    started = monotonic()
    try:
        outcome = owner.run_once()
        elapsed = monotonic() - started
    finally:
        event.remove(engine, "before_cursor_execute", latency)
        event.remove(engine, "commit", commit_latency)
        with schedules.sessions() as db:
            db.execute(text("SELECT set_config('plan_cache_mode',:mode,false)"), {"mode": old_mode})
            db.commit()
    assert outcome["state"] == "ready" and outcome["retired"] == 16, outcome
    assert elapsed < 10 and len(calls) <= 52 and len(commits) == 1
    assert sum(s.startswith("UPDATE usage_pipeline_retirement_work ") for s in calls) == 2
    assert sum(s.startswith("DELETE FROM usage_pipeline_batches ") for s in calls) == 1
    record_property(
        "pipeline_latency_profile",
        json.dumps(
            {
                "retired": 16,
                "client_sql_count": len(calls),
                "commits": len(commits),
                "per_roundtrip_ms": 100,
                "seconds": elapsed,
                "generic_real_warm_batches": 3,
            },
            sort_keys=True,
        ),
    )
