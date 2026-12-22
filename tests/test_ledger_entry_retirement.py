"""Old measurement bodies shrink while exact replay, reversal and new recording stay valid."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from aris.apps.ops.weekly_retention import WeeklyRetentionConfig, automatic_retention_runner
from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.commands.schemas import ActorContext, CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.entry_retirement_models import (
    LedgerEntryRetirementRow,
    LedgerEntryRetirementWorkRow,
    LedgerPostingConfigurationRow,
)
from aris.modules.lyra.entry_retirement_repo import LedgerEntryRetirementRepository
from aris.modules.lyra.entry_retirement_schemas import LedgerEntryRetirement
from aris.modules.lyra.entry_retirement_service import LedgerEntryArtifactMaintenance
from aris.modules.lyra.entry_retirement_work_repo import LedgerEntryRetirementWorkRepository
from aris.modules.lyra.ledger_commands import ReverseUsageMeasurementCommand
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import ReversedMeasurement, UsageLedgerHead, canonical_ledger
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.ledger_segment_schemas import CaptureLedgerSegment, ledger_read_configuration
from aris.modules.lyra.ledger_segment_service import LedgerSegmentService
from aris.modules.lyra.models import StableRecordingLinkRow, UsageLedgerClaim, UsageLedgerEntryRow
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext
from tests.test_derivation_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    verified_week,
)
from tests.test_ledger_operation_retirement import append_future_sampling
from tests.test_ledger_operation_retirement import ready as operations_ready
from tests.test_usage_reversals import KEY

TRACE = UsageTraceConsumeContext(request_id="retired-entry-index")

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
    schedules, definition, incoming, graph, clock, operations = operations_ready(state)
    node = definition.configuration.trace.node_id
    config = ledger_read_configuration(node)
    segment_service = LedgerSegmentService(
        schedules.sessions, configuration=config, clock=schedules.clock
    )
    with schedules.sessions() as db:
        head = UsageLedgerRepository(db).head(node)
    segment = segment_service.capture(
        TRACE,
        CaptureLedgerSegment(
            id=uuid4(), target=head, expected_configuration_fingerprint=config.fingerprint
        ),
    )
    maintenance = LedgerEntryArtifactMaintenance(
        schedules.sessions, tuple(operations.plans.values()), enabled=True, clock=schedules.clock
    )
    return (
        schedules,
        definition,
        incoming,
        graph,
        clock,
        maintenance,
        operations,
        segment_service,
        segment,
    )


def finish(maintenance):
    assert maintenance.discover() == 1 and maintenance.discover() == 0
    count = removed = 0
    for _ in range(16):
        result = maintenance.run_once()
        assert result["state"] in {"ready", "completed"}, result
        count += result["retired"]
        removed += result["removed_bytes"]
        if result["state"] == "completed":
            return count, removed
    pytest.fail("Bounded entry maintenance did not finish")


def test_entry_retirement_keeps_original_replay_reverse_next_sampling_and_saved_week(
    verified_week, monkeypatch, client
):
    schedules, definition, incoming, graph, clock, maintenance, operations, indexer, segment = (
        ready(verified_week)
    )
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    with schedules.sessions() as db:
        caps = DerivationRetirementRepository(db).get_many(
            tuple(UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id)))
        )
        ids = tuple(cap.recording.ledger.entries[0] for cap in caps.values())
        originals = UsageLedgerRepository(db).entries(ids)
        assert all(
            cap.recording.ledger.created_at > originals[cap.recording.ledger.entries[0]].recorded_at
            for cap in caps.values()
        )
        original_operations = UsageLedgerRepository(db).operations(
            tuple(cap.recording.id for cap in caps.values())
        )
        head = UsageLedgerRepository(db).head(definition.configuration.trace.node_id)
        claims_before = db.scalar(select(func.count()).select_from(UsageLedgerClaim))
    count, removed = finish(maintenance)
    assert count == len(ids) and removed > 0
    assert maintenance.next_due_at() is None and maintenance.run_once()["state"] == "idle"
    statements = []

    def capture(connection, cursor, statement, *args):
        statements.append(statement)

    engine = schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with schedules.sessions() as db:
            assert UsageLedgerRepository(db).entries(ids) == originals
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(statements) <= 6
    with schedules.sessions() as db:
        restored = LedgerEntryRetirementRepository(db).get_many(ids)
        assert len(restored) == len(ids)
        anchors = tuple(
            UsageLedgerHead(node_id=e.node_id, revision=e.revision, fingerprint=e.fingerprint)
            for e in tuple(originals.values())[:7]
        )
        UsageLedgerRepository(db).require_open_day_heads(head.node_id, anchors)
        get_many = LedgerEntryRetirementRepository.get_many
        sizes = []

        def oversized_group(repository, ids):
            sizes.append(len(ids))
            if len(ids) > 1:
                raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split retired entry dependencies", 503)
            return get_many(repository, ids)

        with monkeypatch.context() as group_limit:
            group_limit.setattr(LedgerEntryRetirementRepository, "get_many", oversized_group)
            UsageLedgerRepository(db).require_open_day_heads(head.node_id, anchors)
            assert len(anchors) > 1 and sizes == [len(anchors), *([1] * len(anchors))]
        assert UsageLedgerRepository(db).entries(ids) == originals
        assert UsageLedgerRepository(db).head(head.node_id) == head
        assert db.scalar(select(func.count()).select_from(LedgerPostingConfigurationRow)) == 1
        assert db.scalar(select(func.count()).select_from(UsageLedgerClaim)) == claims_before
        prefix = UsageLedgerRepository(db).prefix(head)
        assert {entry.id: entry for entry in prefix if entry.id in ids} == originals
        original_bytes = sum(len(canonical_ledger(entry).encode()) for entry in originals.values())
        after_bytes = sum(
            len(raw.encode())
            for raw in db.scalars(
                select(UsageLedgerEntryRow.canonical_entry).where(
                    UsageLedgerEntryRow.id.in_(tuple(str(id) for id in ids))
                )
            )
        )
        after_bytes += sum(
            len(raw.encode())
            for raw in db.scalars(select(LedgerEntryRetirementRow.canonical_tombstone))
        )
        after_bytes += sum(
            len(raw.encode())
            for raw in db.scalars(select(LedgerPostingConfigurationRow.canonical_configuration))
        )
        assert original_bytes - after_bytes == removed
        with pytest.raises(DomainError) as budget:
            LedgerSegmentRepository(db).targets((ids[0],), 512)
        assert budget.value.code == "USAGE_SOURCE_TOO_LARGE"
        for entry in originals.values():
            assert canonical_ledger(restored[entry.id].original) == canonical_ledger(entry)
            assert UsageLedgerRepository(db).entry(entry.id) == entry
            assert UsageLedgerRepository(db).revision(entry.node_id, entry.revision) == entry
            assert LedgerSegmentRepository(db).targets((entry.id,), 65536) == (entry,)
        assert (
            UsageLedgerRepository(db).operations(tuple(original_operations)) == original_operations
        )
    assert indexer.reverify(segment.request.id) == segment
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    # The original operation bodies can retire afterwards and still recover the
    # exact receipt through restored original measurement entries.
    assert finish(operations)[0] == len(ids)
    with schedules.sessions() as db:
        assert (
            UsageLedgerRepository(db).operations(tuple(original_operations)) == original_operations
        )
    target = originals[ids[0]]
    actor = str(target.details.measurement.owner_id)
    role, permission = str(uuid4()), str(uuid4())
    with schedules.sessions.begin() as db:
        db.add(Role(id=role, name="retired-entry-reviewer"))
        db.add(Permission(id=permission, name="usage.adjust"))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=actor,
                role_id=role,
                scope_type="node",
                scope_id=target.node_id,
            )
        )
    writer = graph.pump.jobs.stable_recorder.ledger
    commands = CommandService(
        schedules.sessions,
        [ReverseUsageMeasurementCommand(writer)],
        confirmation_key=KEY,
        clock=schedules.clock,
    )
    review = commands.execute(
        CommandContext(
            actor_id=actor, request_id="retired-entry-review", idempotency_key="entry-reversal"
        ),
        CommandRequest(
            command="usage.reverse_measurement",
            scope={"type": "node", "id": target.node_id},
            parameters=dict(
                target_id=str(target.id),
                expected_target_fingerprint=target.fingerprint,
                expected_target_revision=target.revision,
                reason="Synthetic retirement review",
            ),
        ),
    )
    result = commands.confirm(
        ActorContext(actor_id=actor, request_id="retired-entry-confirm"),
        ConfirmCommand(command_id=review.command_id, proof=review.proof),
    )
    assert result.state == "succeeded" and result.result["effect"] == "reversed"
    reversal = writer.exact(UUID(result.result["entries"][0]))
    assert (
        isinstance(reversal.details, ReversedMeasurement)
        and reversal.details.target_id == target.id
    )
    assert writer.exact(target.id) == target
    assert commands.confirm(
        ActorContext(actor_id=actor, request_id="retired-entry-confirm-again"),
        ConfirmCommand(command_id=review.command_id, proof=review.proof),
    ).duplicate
    with schedules.sessions() as db:
        later_head = UsageLedgerRepository(db).head(target.node_id)
    next_segment = indexer.capture(
        TRACE,
        CaptureLedgerSegment(
            id=uuid4(),
            target=later_head,
            previous=segment.reference(),
            expected_configuration_fingerprint=indexer.configuration.fingerprint,
        ),
    )
    assert indexer.reverify(next_segment.request.id) == next_segment
    append_future_sampling(schedules, definition, clock, graph, client, monkeypatch)
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    for repository, attribute, replacement in (
        (DerivationRetirementRepository, "get_many", lambda *args: {}),
        (LedgerEntryRetirementRepository, "get_many", lambda *args: {}),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(repository, attribute, replacement)
            with schedules.sessions() as db, pytest.raises(DomainError) as missing:
                UsageLedgerRepository(db).entry(target.id)
            assert missing.value.status == 503
    for sql in (
        "UPDATE usage_ledger_entries SET canonical_entry='{}' WHERE id=:id",
        "DELETE FROM usage_ledger_entries WHERE id=:id",
        "DELETE FROM usage_ledger_entry_retirements WHERE entry_id=:id",
        "DELETE FROM usage_ledger_posting_configurations",
    ):
        with schedules.sessions.begin() as db, pytest.raises(DBAPIError):
            db.execute(text(sql), dict(id=str(target.id)))
    config = Config("alembic.ini")
    if engine.dialect.name == "sqlite":
        # SQLite can reach the populated segment-table FK before it reaches 0084.
        # Exercise the actual 0084 guard against those same real retired entries.
        revision = ScriptDirectory.from_config(config).get_revision("0084")
        with (
            engine.connect() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            with pytest.raises(
                RuntimeError, match="Retired ledger entry bodies require.*forward repair"
            ):
                revision.module.downgrade()
    try:
        command.downgrade(config, "0083")
    except IntegrityError as error:
        assert engine.dialect.name == "sqlite"
        assert str(error.orig) == "FOREIGN KEY constraint failed"
        assert error.statement.strip() == "DROP TABLE usage_ledger_segments"
    except RuntimeError as error:
        assert "forward repair" in str(error)
    else:
        pytest.fail("Downgrade discarded schema required for retained ledger entries")


def test_wrong_sources_and_audit_failure_cannot_leave_retired_entry_bodies(verified_week):
    from aris.core.audit import AuditEntry

    schedules, _, _, _, clock, maintenance, _, _, segment = ready(verified_week)
    assert maintenance.discover() == 1
    with schedules.sessions() as db:
        id = UUID(db.scalar(select(DerivationRetirementRow.derivation_id).limit(1)))
        cap = DerivationRetirementRepository(db).get(id)
        entry = UsageLedgerRepository(db).entry(cap.recording.ledger.entries[0])
        candidates = LedgerEntryRetirementWorkRepository(db)
        page = candidates.candidates(cap.work_id, None, None)
        assert page
        for entry_id, derivation_id, _, _ in page:
            receipt = db.get(DerivationRetirementRow, str(derivation_id))
            assert db.get(StableRecordingLinkRow, receipt.operation_id).entry_id == str(entry_id)
        first_id, _, _, stamp = page[0]
        rest = candidates.candidates(cap.work_id, stamp, str(first_id))
        assert rest[: len(page) - 1] == page[1:]
        assert all(item[0] != first_id for item in rest)
        before = tuple(
            db.scalars(select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id))
        )
    values = dict(
        entry_id=entry.id,
        work_id=cap.work_id,
        derivation_id=id,
        derivation_retirement_fingerprint=cap.fingerprint,
        retired_at=clock["now"],
        segment_id=segment.request.id,
        segment_fingerprint=segment.fingerprint,
        posting_configuration_fingerprint=entry.details.configuration.fingerprint,
        original_request_id=entry.request_id,
        original_body_bytes=len(canonical_ledger(entry).encode()),
    )
    for changes in (
        {"segment_fingerprint": "f" * 64},
        {"derivation_retirement_fingerprint": "f" * 64},
        {"original_request_id": "changed-request"},
        {"original_body_bytes": values["original_body_bytes"] + 1},
        {"work_id": uuid4()},
    ):
        unchecked = LedgerEntryRetirement.model_construct(
            **{**values, **changes}, fingerprint="0" * 64
        )
        value = LedgerEntryRetirement(
            **{**values, **changes}, fingerprint=unchecked.content_fingerprint()
        )
        with schedules.sessions.begin() as db, pytest.raises(DBAPIError):
            LedgerEntryRetirementRepository(db).append_many(((value, entry.details.configuration),))

    def fail_audit(mapper, connection, row):
        if row.action == "lyra.ledger_entry_artifacts.retired":
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Synthetic audit failure", 503)

    event.listen(AuditEntry, "before_insert", fail_audit)
    try:
        result = maintenance.run_once()
    finally:
        event.remove(AuditEntry, "before_insert", fail_audit)
    assert result["state"] == "waiting" and result["retired"] == 0
    with schedules.sessions() as db:
        assert (
            tuple(
                db.scalars(
                    select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id)
                )
            )
            == before
        )
        assert db.scalar(select(func.count()).select_from(LedgerEntryRetirementRow)) == 0
        assert db.scalar(select(func.count()).select_from(LedgerPostingConfigurationRow)) == 0
        progress = db.get(LedgerEntryRetirementWorkRow, str(cap.work_id))
        stamp = utc(progress.updated_at)
        assert progress.after_id is None and progress.retired_count == 0 and progress.failures == 1
        assert utc(progress.available_at) == clock["now"] + timedelta(seconds=60)
    with pytest.raises(DomainError) as stale:
        maintenance.retry(cap.work_id, stamp - timedelta(seconds=1))
    assert stale.value.status == 409
    clock["now"] += timedelta(seconds=60)
    maintenance.retry(cap.work_id, stamp)
    assert maintenance.run_once()["retired"] > 0
    assert maintenance.run_once()["state"] == "completed"
    assert maintenance.next_due_at() is None


def test_weekly_runner_drains_enabled_entry_work_and_preserves_disabled_json(verified_week):
    schedules, definition, _, _, _, maintenance, _, _, _ = ready(verified_week)
    fields = dict(
        enabled=True,
        database_url=schedules.sessions.kw["bind"].url.render_as_string(hide_password=False),
        plans=(definition,),
        day_details_enabled=True,
        derivation_artifacts_enabled=True,
    )
    original = WeeklyRetentionConfig(**fields)
    assert "ledger_entry_artifacts_enabled" not in original.model_dump_json()
    with pytest.raises(ValueError):
        WeeklyRetentionConfig(
            **{
                **fields,
                "derivation_artifacts_enabled": False,
                "ledger_entry_artifacts_enabled": True,
            }
        )
    runner = automatic_retention_runner(
        WeeklyRetentionConfig(
            **fields, ledger_entry_artifacts_enabled=True, ledger_operation_artifacts_enabled=True
        ),
        schedules.sessions,
        clock=schedules.clock,
    )
    result, due = runner.drain()
    assert result["retired_ledger_entry_bodies"] > 0 and result["removed_ledger_entry_bytes"] > 0
    assert result["retired_ledger_operation_bodies"] > 0 and not result["needs_attention"]
    again, due = runner.drain()
    assert not again["retired_ledger_entry_bodies"] and due is None
    assert maintenance.next_due_at() is None


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"),
    reason="Native PostgreSQL entry and progress locks required",
)
def test_native_two_entry_workers_keep_unique_retirements_and_progress(verified_week):
    schedules, _, _, _, _, maintenance, _, _, _ = ready(verified_week)
    assert maintenance.discover() == 1
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=5)
        return maintenance.run_once()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert all(result["state"] in {"ready", "completed", "idle"} for result in results)
    with schedules.sessions() as db:
        row = db.scalar(select(LedgerEntryRetirementWorkRow))
        assert (
            db.scalar(select(func.count()).select_from(LedgerEntryRetirementRow))
            == row.retired_count
            > 0
        )


def test_empty_entry_retirement_migration_roundtrip(database_url, monkeypatch):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0085")
    command.upgrade(cfg, "0085")
    command.downgrade(cfg, "0084")
    command.upgrade(cfg, "0085")
    command.upgrade(cfg, "0083")
    command.upgrade(cfg, "0084")
    engine = create_engine(database_url)
    try:
        assert "usage_ledger_entry_retirements" in inspect(engine).get_table_names()
        command.downgrade(cfg, "0083")
        assert "usage_ledger_entry_retirements" not in inspect(engine).get_table_names()
        command.upgrade(cfg, "0085")
    finally:
        engine.dispose()
