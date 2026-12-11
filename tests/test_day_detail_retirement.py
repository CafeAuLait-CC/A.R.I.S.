from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.weekly_retention_workflow import WeeklyRetentionWorkflow
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.build_inventory_repo import BuildInventoryRepository
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow, DaySnapshotProvenanceRow
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.day_detail_schemas import DayDetailMaintenanceContext, DayDetailTarget
from aris.modules.lyra.day_detail_service import DayDetailMaintenance
from aris.modules.lyra.retained_day_source import retained_day_sources_in_transaction
from aris.modules.lyra.retention_service import retained_day_archive_boundary_in_transaction
from aris.modules.lyra.week_retention_work_schemas import RetentionStep, WeekRetentionRequest
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from tests.test_verified_week_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "verified_week",
]


def prepare(state, *, eligible=True):
    schedules, definition, incoming, _, _, clock, *_ = state
    day = daily_coverage_targets(definition, incoming.week)[0]
    checked = schedules.evidence_review(definition, incoming.week).checked_days[0]
    work = WeekRetentionWorkService(
        schedules.sessions,
        (definition.id,),
        enabled=True,
        clock=schedules.clock,
    )
    request = WeekRetentionRequest(
        plan_id=definition.id,
        definition_fingerprint=definition.fingerprint,
        source=incoming.batch.source,
        week=incoming.week,
        report_fingerprint=incoming.expected_report_fingerprint,
    )
    work.register(request)
    work.run_once(
        lambda _: RetentionStep(
            state="ready",
            stage="details",
            detail={"proof_day_index": 7, "detail_day_index": 0},
        )
    )
    maintenance = CompletedBuildMaintenance(schedules.sessions, clock=schedules.clock)
    seal_request = SealCompletedBuild(
        plan_id=day.plan_id,
        expected_snapshot_fingerprint=checked.snapshot_fingerprint,
        before=day.query.end_at + timedelta(days=6),
        timezone="UTC",
    )
    for _ in range(4):
        status = maintenance.inspect(seal_request)
        if status.next_batch is None:
            break
        maintenance.retire(
            BuildProofMaintenanceContext(request_id="day-detail-fixture"), status.next_batch
        )
    else:
        pytest.fail("Working proofs did not finish")
    if eligible:
        clock["now"] += timedelta(days=7)
    claim = work.claim()
    assert claim is not None and claim.stage == "details"
    target = DayDetailTarget(
        work_id=request.id,
        node_id="node-a",
        week=incoming.week,
        timezone="UTC",
        build_plan_id=day.plan_id,
        snapshot_id=day.snapshot_id,
        expected_snapshot_fingerprint=checked.snapshot_fingerprint,
        expected_rollup_fingerprint=checked.rollup_fingerprint,
        expected_report_fingerprint=request.report_fingerprint,
    )
    context = DayDetailMaintenanceContext(
        request_id="day-detail-test", lease_token=claim.lease_token
    )
    service = DayDetailMaintenance(
        schedules.sessions,
        (definition.id,),
        enabled=True,
        # The shared fixture may be created after this historical week expired.
        # Keep the negative case inside an explicit retention period as time moves on.
        keep_complete_weeks=1
        if eligible
        else max(1, (clock["now"].date() - incoming.week).days // 7),
        clock=schedules.clock,
    )
    return (
        schedules,
        definition,
        work,
        claim,
        target,
        context,
        service,
        maintenance,
        seal_request,
        clock,
    )


def test_day_detail_exit_keeps_summary_source_keys_and_idempotent_proof_reads(
    verified_week, monkeypatch
):
    schedules, definition, work, claim, target, context, service, builds, seal_request, _ = prepare(
        verified_week
    )
    before = schedules.verify_daily_week(CONTEXT, definition, target.week)
    with schedules.sessions() as db:
        windows = UsageWindowRepository(db)
        saved = windows.get(target.snapshot_id)
        summary = DailyUsageRollupRepository(db).get(target.node_id, (target.snapshot_id,))
        freeze = retained_day_archive_boundary_in_transaction(
            db,
            saved.window.query,
            target.snapshot_id,
            saved.fingerprint,
            include_session_context=False,
        )
    ids = (target.snapshot_id,)
    with ExitStack() as stack:
        if schedules.sessions.kw["bind"].dialect.name == "postgresql":
            reader = stack.enter_context(schedules.sessions())
            reader.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            assert ids[0] in BuildInventoryRepository(reader).live_sealed_bindings(ids)
            assert not DayDetailRepository(reader).completed_batch(ids)
        with schedules.sessions.begin() as db:
            result = service.retire_in_transaction(db, context, target)
        if schedules.sessions.kw["bind"].dialect.name == "postgresql":
            assert ids[0] in BuildInventoryRepository(reader).live_sealed_bindings(ids)
            assert not DayDetailRepository(reader).completed_batch(ids)
    with schedules.sessions() as fresh:
        assert not BuildInventoryRepository(fresh).live_sealed_bindings(ids)
        receipt, header = DayDetailRepository(fresh).completed_batch(ids)[ids[0]]
        assert receipt == result.receipt and header.snapshot_fingerprint == saved.fingerprint
        with monkeypatch.context() as patch:
            patch.setattr(
                UsageWindowRepository, "retained", lambda *_: pytest.fail("reread retired detail")
            )
            sources = retained_day_sources_in_transaction(
                fresh,
                target.node_id,
                {target.snapshot_id: (saved.window.query, saved.fingerprint)},
                include_session_context=False,
            )
            assert sources[target.snapshot_id].freeze == freeze
    assert (
        not result.duplicate
        and result.receipt.original_canonical_bytes > result.receipt.replacement_canonical_bytes
    )
    with schedules.sessions.begin() as db:
        replay = service.retire_in_transaction(db, context, target)
    assert replay.duplicate and replay.receipt == result.receipt
    assert work.finish(
        claim,
        RetentionStep(
            state="ready",
            stage="details",
            detail={"proof_day_index": 7, "detail_day_index": 1},
        ),
    )
    with schedules.sessions() as db:
        windows = UsageWindowRepository(db)
        with pytest.raises(DomainError) as expired:
            windows.get(target.snapshot_id)
        assert expired.value.code == "USAGE_DETAIL_EXPIRED" and expired.value.status == 410
        assert windows.node_fingerprints(target.node_id, (target.snapshot_id,)) == {
            target.snapshot_id: saved.fingerprint
        }
        assert windows.interval_fingerprints(target.node_id, (target.snapshot_id,)) == {}
        assert windows.stored_body_bytes(target.node_id, (target.snapshot_id,)) == {}
        header = windows.retained(target.snapshot_id)
        assert header.snapshot_fingerprint == saved.fingerprint
        assert DailyUsageRollupRepository(db).get(target.node_id, (target.snapshot_id,)) == summary
        assert (
            retained_day_archive_boundary_in_transaction(
                db,
                saved.window.query,
                target.snapshot_id,
                saved.fingerprint,
                include_session_context=False,
            )
            == freeze
        )
    assert schedules.verify_daily_week(CONTEXT, definition, target.week) == before
    assert builds.inspect(seal_request).state == "complete"
    seal = builds.seal(BuildProofMaintenanceContext(request_id="expired-seal-replay"), seal_request)
    assert seal.snapshot_fingerprint == target.expected_snapshot_fingerprint
    with pytest.raises(DomainError) as denied:
        UsageWindowReader(schedules.sessions).read(
            ActorContext(actor_id=uuid4(), request_id="foreign-expired-detail"),
            target.snapshot_id,
        )
    assert denied.value.code == "PERMISSION_DENIED" and denied.value.status == 403
    with schedules.sessions.begin() as db:
        assert service.retire_in_transaction(db, context, target).duplicate
    for sql in (
        "UPDATE usage_window_snapshots SET canonical_snapshot=canonical_snapshot",
        "UPDATE usage_day_snapshot_provenance SET fingerprint=fingerprint",
        "DELETE FROM usage_day_detail_retirements",
        "DELETE FROM usage_window_snapshots",
    ):
        with pytest.raises(DBAPIError, match="immutable"), schedules.sessions.begin() as db:
            db.execute(text(sql))


def test_day_detail_exit_rejects_early_wrong_source_and_stale_lease_without_changes(verified_week):
    schedules, definition, work, claim, target, context, service, _, _, clock = prepare(
        verified_week, eligible=False
    )
    for altered_context, altered_target, message in (
        (context, target, "retained natural weeks"),
        (
            context,
            target.model_copy(update={"expected_snapshot_fingerprint": "f" * 64}),
            "snapshot differs",
        ),
        (context, target.model_copy(update={"node_id": "foreign-node"}), "selected work"),
        (context.model_copy(update={"lease_token": uuid4()}), target, "lease"),
    ):
        with pytest.raises(DomainError, match=message), schedules.sessions.begin() as db:
            service.retire_in_transaction(db, altered_context, altered_target)
    clock["now"] = claim.expires_at + timedelta(microseconds=1)
    with pytest.raises(DomainError, match="lease"), schedules.sessions.begin() as db:
        service.retire_in_transaction(db, context, target)
    assert work.exact(target.work_id).detail["detail_day_index"] == 0
    with schedules.sessions() as db:
        assert UsageWindowRepository(db).get(target.snapshot_id) is not None
        assert DayDetailRepository(db).provenance(target.snapshot_id) is None
        assert DayDetailRepository(db).completed(target.snapshot_id) is None
    replacement = work.claim()
    assert replacement is not None and replacement.lease_token != claim.lease_token
    workflow = WeeklyRetentionWorkflow(
        schedules,
        work,
        (definition,),
        day_details_enabled=True,
        keep_complete_detail_weeks=service.keep_complete_weeks,
    )
    waiting = workflow(replacement.request)
    assert waiting.state == "waiting" and waiting.stage == "details"
    assert waiting.reason == "WAITING_DETAIL_RETENTION_PERIOD"
    assert waiting.next_due_at > clock["now"] + timedelta(hours=1)
    assert work.finish(replacement, waiting)
    assert work.run_once(workflow).state == "idle"
    assert work.next_due_at() == waiting.next_due_at


def test_day_detail_body_and_receipt_rollback_together_when_audit_write_fails(verified_week):
    schedules, _, _, _, target, context, service, *_ = prepare(verified_week)
    engine = schedules.sessions.kw["bind"]

    def interrupt(conn, cursor, statement, *args):
        if statement.lower().startswith("insert into audit_logs"):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture audit unavailable", 503)

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with (
            pytest.raises(DomainError, match="audit unavailable"),
            schedules.sessions.begin() as db,
        ):
            service.retire_in_transaction(db, context, target)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    with schedules.sessions() as db:
        assert UsageWindowRepository(db).get(target.snapshot_id) is not None
        assert db.scalar(select(DaySnapshotProvenanceRow.snapshot_id)) is None
        assert db.scalar(select(DayDetailRetirementRow.id)) is None
    with schedules.sessions.begin() as db:
        assert not service.retire_in_transaction(db, context, target).duplicate
