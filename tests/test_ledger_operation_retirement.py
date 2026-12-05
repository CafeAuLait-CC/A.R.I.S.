"""Expired operation bodies can shrink only while exact original success remains replayable."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.ops.weekly_retention import WeeklyRetentionConfig, automatic_retention_runner
from aris.core.contracts import DomainError
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.models import UsageLedgerEntryRow, UsageLedgerOperationRow
from aris.modules.lyra.operation_retirement_models import (
    LedgerOperationRetirementRow,
    LedgerOperationRetirementWorkRow,
)
from aris.modules.lyra.operation_retirement_repo import LedgerOperationRetirementRepository
from aris.modules.lyra.operation_retirement_schemas import (
    LedgerOperationRetirement,
    operation_tombstone,
)
from aris.modules.lyra.operation_retirement_service import LedgerOperationArtifactMaintenance
from aris.modules.vega import service as vega_service
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from tests.test_derivation_retirement import (
    CONTEXT,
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
from tests.test_heartbeat import beat, heartbeat
from tests.test_historical_usage_facts import owner, ownership
from tests.test_resource_telemetry import put, resource_batch
from tests.test_usage_ledger import POST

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


def ready(state):
    schedules, definition, incoming, graph, clock, derivations = prepared(state)
    maintenance = LedgerOperationArtifactMaintenance(
        schedules.sessions, tuple(derivations.plans.values()), enabled=True, clock=schedules.clock
    )
    assert maintenance.discover() == 0
    assert derivations.discover() == 1
    for _ in range(8):
        if derivations.run_once()["state"] == "completed":
            break
    else:
        pytest.fail("Source retirement did not finish")
    return schedules, definition, incoming, graph, clock, maintenance


def append_future_sampling(schedules, definition, clock, graph, client, monkeypatch):
    source = UsageArchiveHeadQuery(
        agent_id=definition.configuration.trace.agent_id,
        node_id=definition.configuration.trace.node_id,
    )
    last_seq = VegaUsageArchive(schedules.sessions).head(source).highest_committed_seq
    with schedules.sessions() as db:
        old_head = UsageLedgerRepository(db).head(source.node_id)
    start_at = clock["now"]

    class NextClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = clock["now"]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    with monkeypatch.context() as patch:
        patch.setattr(vega_service, "datetime", NextClock)
        for index in range(4):
            clock["now"] = start_at + timedelta(seconds=15 * (index + 1))
            packet = resource_batch(seq=last_seq + 2 * index + 1, observed_at=clock["now"])
            packet["sent_at"] = clock["now"].isoformat()
            if index < 3:
                packet = ownership(packet, [owner(username="linux-user")])
            else:
                packet["resources"]["compute"].update(reported_processes=0, gpus=[])
            assert put(client, packet).status_code == 200
            assert (
                beat(
                    client,
                    heartbeat(
                        seq=last_seq + 2 * index + 2,
                        observed_at=clock["now"].isoformat(),
                        sent_at=clock["now"].isoformat(),
                    ),
                ).status_code
                == 200
            )
    clock["now"] += timedelta(seconds=60)
    for _ in range(16):
        progress = graph.run_once()
        assert not progress["failures"], progress
        with schedules.sessions() as db:
            new_head = UsageLedgerRepository(db).head(source.node_id)
        if new_head.revision > old_head.revision:
            break
    else:
        pytest.fail("New post-retirement sampling did not produce a new ledger entry")
    return new_head


def test_retired_operation_replays_exact_original_and_preserves_entries_reports_and_fk(
    verified_week, monkeypatch, client
):
    schedules, definition, incoming, graph, clock, maintenance = ready(verified_week)
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    with schedules.sessions() as db:
        derivation_ids = tuple(
            UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id))
        )
        caps = DerivationRetirementRepository(db).get_many(derivation_ids)
        ids = tuple(cap.recording.id for cap in caps.values())
        originals = UsageLedgerRepository(db).operations(ids)
        entries = tuple(
            db.scalars(select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id))
        )
        scalar = tuple(
            db.execute(
                select(
                    UsageLedgerOperationRow.id,
                    UsageLedgerOperationRow.created_at,
                    UsageLedgerOperationRow.request_fingerprint,
                    UsageLedgerOperationRow.result_fingerprint,
                ).order_by(UsageLedgerOperationRow.id)
            )
        )
    disabled = LedgerOperationArtifactMaintenance(
        schedules.sessions, tuple(maintenance.plans.values())
    )
    assert disabled.discover() == 0 and disabled.next_due_at() is None
    assert disabled.run_once()["state"] == "idle"
    assert maintenance.discover() == 1 and maintenance.discover() == 0
    total = removed = 0
    for _ in range(8):
        result = maintenance.run_once()
        assert result["state"] in {"ready", "completed"}, result
        total += result["retired"]
        removed += result["removed_bytes"]
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Operation retirement did not finish")
    assert total == len(ids) and removed > 0
    assert maintenance.next_due_at() is None and maintenance.run_once()["state"] == "idle"
    with schedules.sessions() as db:
        retired = LedgerOperationRetirementRepository(db).get_many(ids)
        assert len(retired) == len(ids)
        assert UsageLedgerRepository(db).operations(ids) == originals
        assert (
            tuple(
                db.scalars(
                    select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id)
                )
            )
            == entries
        )
        assert (
            tuple(
                db.execute(
                    select(
                        UsageLedgerOperationRow.id,
                        UsageLedgerOperationRow.created_at,
                        UsageLedgerOperationRow.request_fingerprint,
                        UsageLedgerOperationRow.result_fingerprint,
                    ).order_by(UsageLedgerOperationRow.id)
                )
            )
            == scalar
        )
        for id, saved in retired.items():
            row = db.get(UsageLedgerOperationRow, str(id))
            assert row.canonical_request == "null" and row.canonical_result == operation_tombstone(
                saved.retirement
            )
            assert UsageLedgerRepository(db).operation(id) == originals[id]
    recorder = graph.pump.jobs.stable_recorder
    for cap in caps.values():
        replay = recorder.record(POST, cap.recording.request)
        assert replay.duplicate and replay.model_copy(update={"duplicate": False}) == cap.recording
        with pytest.raises(DomainError) as mismatch:
            recorder.record(
                POST,
                cap.recording.request.model_copy(
                    update={"expected_acceptance_fingerprint": "f" * 64}
                ),
            )
        assert mismatch.value.status == 409
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    # Continue through real ingress/consumer/recording services after the old
    # bodies retired; new time is not counted by replaying the old receipts.
    append_future_sampling(schedules, definition, clock, graph, client, monkeypatch)
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    with monkeypatch.context() as patch:
        patch.setattr(DerivationRetirementRepository, "get_many", lambda *args: {})
        with pytest.raises(DomainError) as missing, schedules.sessions() as db:
            UsageLedgerRepository(db).operation(ids[0])
        assert missing.value.status == 503
    for sql in (
        "UPDATE usage_ledger_operations SET canonical_result=canonical_result",
        "DELETE FROM usage_ledger_operations",
        "UPDATE usage_ledger_entries SET canonical_entry=canonical_entry",
        "DELETE FROM usage_ledger_operation_retirements",
        "UPDATE usage_ledger_operation_retirements SET fingerprint=fingerprint",
        "UPDATE usage_ledger_operation_retirement_work SET retired_count=0",
    ):
        with pytest.raises(DBAPIError, match="immutable"), schedules.sessions.begin() as db:
            db.execute(text(sql))
    with pytest.raises(RuntimeError, match="forward repair"):
        command.downgrade(Config("alembic.ini"), "0082")


def test_operation_retirement_failure_is_atomic_and_forged_source_cannot_replace_body(
    verified_week,
):
    schedules, _, _, _, clock, maintenance = ready(verified_week)
    assert maintenance.discover() == 1
    with schedules.sessions() as db:
        id = UUID(db.scalar(select(DerivationRetirementRow.derivation_id).limit(1)))
        cap = DerivationRetirementRepository(db).get(id)
        old = db.get(UsageLedgerOperationRow, str(cap.recording.id))
        original_bodies = old.canonical_request, old.canonical_result
        values = dict(
            operation_id=cap.recording.id,
            work_id=cap.work_id,
            derivation_id=id,
            derivation_retirement_fingerprint="f" * 64,
            retired_at=schedules.clock(),
            original_request_bytes=len(old.canonical_request.encode()),
            original_result_bytes=len(old.canonical_result.encode()),
        )
    draft = LedgerOperationRetirement.model_construct(**values, fingerprint="0" * 64)
    forged = LedgerOperationRetirement(**values, fingerprint=draft.content_fingerprint())
    with pytest.raises(DBAPIError, match="source differs"), schedules.sessions.begin() as db:
        LedgerOperationRetirementRepository(db).append_many((forged,))
    engine = schedules.sessions.kw["bind"]

    def fail(connection, cursor, statement, *args):
        if statement.lower().startswith("insert into audit_logs"):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Synthetic audit failure", 503)

    event.listen(engine, "before_cursor_execute", fail)
    try:
        result = maintenance.run_once()
        assert result["state"] == "waiting" and not result["retired"], result
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(LedgerOperationRetirementRow)) == 0
        old = db.get(UsageLedgerOperationRow, str(cap.recording.id))
        assert (old.canonical_request, old.canonical_result) == original_bodies
    clock["now"] += timedelta(seconds=60)
    assert maintenance.run_once()["retired"] > 0


def test_operation_retirement_native_workers_serialize_one_week(verified_week):
    if verified_week[0].sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL operation/progress locks require the native database")
    schedules, _, _, _, _, maintenance = ready(verified_week)
    assert maintenance.discover() == 1
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=5)
        return maintenance.run_once()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert all(result["state"] in {"ready", "completed", "idle"} for result in results)
    with schedules.sessions() as db:
        row = db.scalar(select(LedgerOperationRetirementWorkRow))
        count = db.scalar(select(func.count()).select_from(LedgerOperationRetirementRow))
        assert count == row.retired_count and count > 0


def test_empty_operation_retirement_migration_roundtrip(database_url, monkeypatch):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0082")
    command.upgrade(cfg, "0083")
    engine = create_engine(database_url)
    try:
        assert "usage_ledger_operation_retirements" in inspect(engine).get_table_names()
        command.downgrade(cfg, "0082")
        assert "usage_ledger_operation_retirements" not in inspect(engine).get_table_names()
        command.upgrade(cfg, "0083")
    finally:
        engine.dispose()


def test_weekly_runner_processes_enabled_operations_then_has_no_idle_deadline(verified_week):
    schedules, definition, _, _, _, _ = ready(verified_week)
    fields = dict(
        enabled=True,
        database_url=schedules.sessions.kw["bind"].url.render_as_string(hide_password=False),
        plans=(definition,),
        day_details_enabled=True,
        derivation_artifacts_enabled=True,
    )
    original = WeeklyRetentionConfig(**fields)
    assert "ledger_operation_artifacts_enabled" not in original.model_dump_json()
    with pytest.raises(ValueError):
        WeeklyRetentionConfig(
            **{
                **fields,
                "derivation_artifacts_enabled": False,
                "ledger_operation_artifacts_enabled": True,
            }
        )
    config = WeeklyRetentionConfig(**fields, ledger_operation_artifacts_enabled=True)
    runner = automatic_retention_runner(config, schedules.sessions, clock=schedules.clock)
    assert runner.workflow.ledger_operation_artifacts.enabled
    result, due = runner.drain()
    assert (
        result["retired_ledger_operation_bodies"] > 0
        and result["removed_ledger_operation_bytes"] > 0
    )
    assert not result["needs_attention"] and due is None
    again, due = runner.drain()
    assert (
        not again["retired_ledger_operation_bodies"]
        and not again["discovered_ledger_operation_weeks"]
    )
    assert due is None and runner.workflow.ledger_operation_artifacts.next_due_at() is None
