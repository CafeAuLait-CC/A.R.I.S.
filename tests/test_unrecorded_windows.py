from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select, update

from aris.core.contracts import DomainError
from aris.modules.lyra import window_source_verification
from aris.modules.lyra.coverage_build_schemas import (
    AdmitCoverageWindow,
    CreateUnrecordedCoverageBuild,
)
from aris.modules.lyra.unrecorded_window import is_unrecorded_window
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.vega.models import AgentMessage
from tests.test_coverage_builds import (
    POST,
    acceptance,
    admin_state,
    build_request,
    build_service,
    derivations,
    drain,
    history_state,
    ledger,
    partition_recording,
    service_for,
    stable_recording,
)

__all__ = [
    "acceptance",
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_recording",
]


def test_unrecorded_day_has_no_source_steps_and_keeps_unknown_actual_use(
    stable_recording, monkeypatch
):
    writer, _, _ = stable_recording
    build = build_service(service_for(writer))
    config = build.coverage.configuration
    floor = config.recording.recording_start_at
    target = AdmitCoverageWindow(
        id=uuid4(),
        query=UsageWindowQuery(
            node_id=config.trace.node_id, start_at=floor - timedelta(days=1), end_at=floor
        ),
        expected_configuration_fingerprint=config.fingerprint,
    )
    plan = build.admit_current(POST, target)
    assert isinstance(plan.request, CreateUnrecordedCoverageBuild)
    assert plan.target_revision == plan.start_revision == 0 and plan.tail is None
    assert build.exact(plan.request.id) == plan
    assert build.admit_current(POST, target) == plan
    receipt = build.finish(POST, plan.request.id)
    window = receipt.snapshot.window
    assert not receipt.duplicate and is_unrecorded_window(window)
    assert window.manifests == () and not window.source_prefix_complete
    assert window.recorded_microseconds == window.verified_usage_microseconds == 0
    assert window.total_usage_microseconds is None and not window.quota_usage_available
    assert build.finish(POST, plan.request.id).duplicate

    def no_raw(*args, **kwargs):
        raise AssertionError("Unrecorded configuration read an original source")

    monkeypatch.setattr(build.coverage, "reverify_in_transaction", no_raw)
    monkeypatch.setattr(build.windows.archive, "head_in_transaction", no_raw)
    assert build.windows.reverify_unrecorded(plan.window_id) == receipt.snapshot
    assert build.progress(plan.request.id).window_saved


def test_previously_admitted_unrecorded_dates_keep_their_original_proof_chain(stable_recording):
    writer, _, _ = stable_recording
    build = build_service(service_for(writer))
    config = build.coverage.configuration
    floor = config.recording.recording_start_at
    request = build_request(build).model_copy(
        update={
            "query": UsageWindowQuery(
                node_id=config.trace.node_id, start_at=floor - timedelta(days=1), end_at=floor
            )
        }
    )
    plan = build.create(POST, request)
    assert plan.target_revision > 0 and not isinstance(plan.request, CreateUnrecordedCoverageBuild)
    target = AdmitCoverageWindow(
        id=request.id, query=request.query, expected_configuration_fingerprint=config.fingerprint
    )
    assert build.admit_current(POST, target) == plan
    saved = drain(build, plan).snapshot
    assert saved.request.manifests and is_unrecorded_window(saved.window)
    assert build.windows.reverify_unrecorded(saved.request.id) == saved
    assert build.exact(plan.request.id) == plan


def test_unrecorded_kind_refuses_crossing_floor_and_rolls_back_failed_saves(stable_recording):
    writer, _, _ = stable_recording
    build = build_service(service_for(writer))
    regular = build_request(build)
    invalid = CreateUnrecordedCoverageBuild.model_validate(
        {**regular.model_dump(mode="json"), "unrecorded_period": True}
    )
    with pytest.raises(DomainError) as outside:
        build.create(POST, invalid)
    assert outside.value.code == "CONFLICT"
    floor = build.coverage.configuration.recording.recording_start_at
    target = AdmitCoverageWindow(
        id=uuid4(),
        query=regular.query.model_copy(
            update={"start_at": floor - timedelta(days=1), "end_at": floor}
        ),
        expected_configuration_fingerprint=regular.expected_configuration_fingerprint,
    )
    build.admit_current(POST, target)
    engine = build.sessions.kw["bind"]

    def fail(_):
        raise RuntimeError("fixture before unrecorded save")

    event.listen(engine, "commit", fail)
    try:
        with pytest.raises(RuntimeError, match="fixture before unrecorded save"):
            build.finish(POST, target.id)
    finally:
        event.remove(engine, "commit", fail)
    assert not build.progress(target.id).window_saved
    assert is_unrecorded_window(build.finish(POST, target.id).snapshot.window)
    normal = build.create(POST, regular)
    snapshot = drain(build, normal).snapshot
    with pytest.raises(DomainError) as not_unrecorded:
        build.windows.reverify_unrecorded(snapshot.request.id)
    assert not_unrecorded.value.code == "CONFLICT"


def test_postgres_parallel_verification_uses_exporters_snapshot_and_closes_failed_reads(
    stable_recording, monkeypatch
):
    writer, _, _ = stable_recording
    build = build_service(service_for(writer))
    engine = build.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL exported MVCC snapshots")
    normal = build.create(POST, build_request(build))
    snapshot = drain(build, normal).snapshot
    assert snapshot.request.manifests
    monkeypatch.setattr(window_source_verification, "PARALLEL_MANIFEST_THRESHOLD", 1)
    monkeypatch.setattr(window_source_verification, "SOURCE_GROUP_SIZE", 1)
    with build.sessions() as db:
        originals = dict(
            db.execute(select(AgentMessage.message_id, AgentMessage.fingerprint)).all()
        )
    changed = False

    def change_after_export(conn, cursor, statement, *args):
        nonlocal changed
        if statement == "SELECT pg_export_snapshot()" and not changed:
            changed = True
            with engine.begin() as other:
                other.execute(update(AgentMessage).values(fingerprint="f" * 64))

    event.listen(engine, "after_cursor_execute", change_after_export)
    try:
        # A fresh transaction without SET TRANSACTION SNAPSHOT would see bad source
        # fingerprints. Every child must instead see the exporter's older original view.
        assert build.windows.reverify(snapshot.request.id) == snapshot
        assert changed
    finally:
        event.remove(engine, "after_cursor_execute", change_after_export)
    with pytest.raises(DomainError):
        build.windows.reverify(snapshot.request.id)
    with engine.begin() as db:
        for id, fp in originals.items():
            db.execute(
                update(AgentMessage).where(AgentMessage.message_id == id).values(fingerprint=fp)
            )
    assert build.windows.reverify(snapshot.request.id) == snapshot
    original = build.coverage.reverify_in_transaction

    def broken(*args, **kwargs):
        raise DomainError("CONFLICT", "fixture parallel source failure", 409)

    with monkeypatch.context() as patch:
        patch.setattr(build.coverage, "reverify_in_transaction", broken)
        with pytest.raises(DomainError, match="fixture parallel source failure"):
            build.windows.reverify(snapshot.request.id)
    assert build.coverage.reverify_in_transaction == original
    assert build.windows.reverify(snapshot.request.id) == snapshot
    # A parent connection already owns a consistent read snapshot. Scarce
    # spare connections must not prevent it from verifying the same evidence.
    for spare in (0, 1):
        seen_connections = set()
        source_changed = False

        def in_parent(db, selection_id, *, seen_connections=seen_connections):
            nonlocal source_changed
            seen_connections.add(db.connection())
            if not source_changed:
                source_changed = True
                with engine.begin() as other:
                    other.execute(update(AgentMessage).values(fingerprint="f" * 64))
            return original(db, selection_id)

        def no_children(*args, **kwargs):
            raise AssertionError("Sequential verification must not create child reads")

        def no_export(conn, cursor, statement, *args):
            assert statement != "SELECT pg_export_snapshot()"

        event.listen(engine, "before_cursor_execute", no_export)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(window_source_verification, "SOURCE_WORKERS", spare)
                patch.setattr(window_source_verification, "ThreadPoolExecutor", no_children)
                patch.setattr(build.coverage, "reverify_in_transaction", in_parent)
                assert build.windows.reverify(snapshot.request.id) == snapshot
                assert source_changed and len(seen_connections) == 1
                with pytest.raises(DomainError):
                    build.windows.reverify(snapshot.request.id)
        finally:
            event.remove(engine, "before_cursor_execute", no_export)
            with engine.begin() as db:
                for message_id, fp in originals.items():
                    db.execute(
                        update(AgentMessage)
                        .where(AgentMessage.message_id == message_id)
                        .values(fingerprint=fp)
                    )
    with monkeypatch.context() as patch:
        patch.setattr(window_source_verification, "SOURCE_WORKERS", 0)
        patch.setattr(window_source_verification, "monotonic", lambda: float("inf"))
        with pytest.raises(DomainError, match="budget exceeded") as expired:
            build.windows.reverify(snapshot.request.id)
        assert expired.value.code == "RETRYABLE_DATABASE_ERROR"
    # Independent verifications must leave capacity to online callers, rather than
    # racing two sets of children into the same finite database connection pool.
    from sqlalchemy import text

    with engine.begin() as other:
        other.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": window_source_verification.SOURCE_VERIFICATION_LOCK},
        )
        with pytest.raises(DomainError, match="owns the read capacity") as busy:
            build.windows.reverify(snapshot.request.id)
        assert busy.value.code == "RETRYABLE_DATABASE_ERROR"
    assert build.windows.reverify(snapshot.request.id) == snapshot


def test_full_unrecorded_week_is_reported_and_checked_without_original_sampling(
    partition_recording, settings, monkeypatch
):
    from datetime import date

    from aris.apps.composition.daily_coverage import daily_coverage_step, verify_daily_coverage
    from aris.core.scheduler.schemas import SchedulerContext
    from aris.modules.lyra.build_seal_schemas import SealCompletedBuild
    from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
    from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
    from tests.test_weekly_coverage_schedule import setup

    schedules, _, definition, _, _ = setup(
        partition_recording, settings, first_week=date(2026, 11, 9)
    )
    definition = definition.model_copy(update={"daily_rollups": True})
    for _attempt in range(24):
        value = daily_coverage_step(
            schedules.sessions,
            definition,
            definition.calendar.first_week,
            clock=schedules.clock,
            status_only=False,
            prefix_proofs_per_tick=8,
            transaction_timeout_ms=30000,
            include_weekly=False,
        )
        if value["state"] == "report_ready":
            break
    else:
        raise AssertionError("Before-start days were not captured in finite empty builds")
    context = SchedulerContext(request_id="unrecorded-week")
    schedules.select(context, definition, status_only=False)
    saved = schedules.complete_daily(context, definition, definition.calendar.first_week)
    assert saved.report.missing_days == () and saved.report.recorded_microseconds == 0
    assert saved.report.total_usage_microseconds is None

    # No raw proof replay is necessary to establish that these days precede the floor.
    def no_source(*args, **kwargs):
        raise AssertionError("Configuration-only check read source facts")

    from aris.modules.lyra.coverage_service import ProcessingCoverageService

    monkeypatch.setattr(ProcessingCoverageService, "reverify_in_transaction", no_source)
    checked = []
    for target in daily_coverage_targets(definition, definition.calendar.first_week):
        evidence = verify_daily_coverage(
            schedules, definition, target.day, record=True, transaction_timeout_ms=30000
        )
        assert (
            not evidence["original_evidence_reverified"]
            and evidence["verification_basis"] == "unrecorded_configuration"
        )
        checked.append(evidence)
        status = CompletedBuildMaintenance(schedules.sessions, clock=schedules.clock).inspect(
            SealCompletedBuild(
                plan_id=target.plan_id,
                expected_snapshot_fingerprint=evidence["snapshot_fingerprint"],
                before=saved.report.end_at,
                timezone="UTC",
            )
        )
        assert status.state == "empty" and status.next_batch is None
    assert (
        len(checked) == 7
        and not schedules.evidence_review(definition, definition.calendar.first_week).pending_days
    )
