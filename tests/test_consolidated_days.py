from datetime import timedelta
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from aris.modules.lyra.build_seal_schemas import SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.consolidated_day_service import ConsolidatedDayService
from aris.modules.lyra.coverage_build_schemas import AdmitCoverageWindow, AdvanceCoverageBuildBatch
from aris.modules.lyra.coverage_build_service import CoverageBuildService
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_schemas import CreateCoverageStream
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.day_provenance import capture_day_provenance
from aris.modules.lyra.models import UsageCoverageManifestRow, UsageWindowSnapshotRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.window_snapshot_service import UsageWindowSnapshotService
from tests.test_administration import NOW
from tests.test_coverage_streams import (
    adjustments,
    admin_state,
    closed,
    consumer,
    coverage,
    derivations,
    fragments,
    history_state,
    incoming,
    ledger,
    next_source,
    partition_recording,
)
from tests.test_trace_consumer import CONTEXT
from tests.test_usage_ledger import POST

__all__ = [
    "adjustments",
    "admin_state",
    "closed",
    "consumer",
    "coverage",
    "derivations",
    "fragments",
    "history_state",
    "ledger",
    "partition_recording",
]


def finalized_day(fragments, monkeypatch, *, days_after=0, complete=True, closing_seconds=None):
    capture, state = fragments
    state.writer.record(POST, state.incoming)
    config = capture.coverage.configuration
    query = coverage_day_query(config.trace.node_id, NOW.date() + timedelta(days=days_after), "UTC")
    at = max(state.service.clock(), query.end_at + timedelta(seconds=120)) + timedelta(seconds=1)
    for obj in (
        state.service,
        state.writer,
        state.service.identities,
        state.service.attestations,
        state.service.attestations.verifier,
        state.service.archive,
    ):
        monkeypatch.setattr(obj, "clock", lambda: at)
    stream = CoverageStreamService(capture)
    initial = stream.create(
        CONTEXT,
        CreateCoverageStream(
            id=coverage_day_id(config.fingerprint, query),
            query=query,
            expected_configuration_fingerprint=config.fingerprint,
        ),
    )
    first = stream.advance(CONTEXT, incoming(initial))
    second = stream.advance(CONTEXT, incoming(first.state))
    next_source(
        state,
        int((query.end_at - NOW).total_seconds()) if closing_seconds is None else closing_seconds,
    )
    final = stream.advance(CONTEXT, incoming(second.state)) if complete else second
    if complete:
        assert final.state.position.covered_until == query.end_at
        assert not final.state.position.requires_rebuild
    windows = UsageWindowSnapshotService(
        capture.sessions,
        capture.coverage,
        state.service.archive,
        state.service.identities,
        configuration=config,
        clock=lambda: at,
        timeout_ms=30000,
    )
    target = AdmitCoverageWindow(
        id=uuid4(), query=query, expected_configuration_fingerprint=config.fingerprint
    )
    return ConsolidatedDayService(windows), target, state, final.state


def test_closed_day_reuses_journal_without_replaying_packets_and_matches_fixed_build(
    fragments, monkeypatch
):
    service, target, state, stream = finalized_day(fragments, monkeypatch)
    replay = CoverageBuildService(
        service.windows.coverage, service.windows, clock=service.windows.clock
    )
    traditional = replay.admit_current(CONTEXT, target.model_copy(update={"id": uuid4()}))
    replay.advance_batch(
        CONTEXT,
        AdvanceCoverageBuildBatch(
            id=traditional.request.id,
            expected_plan_fingerprint=traditional.fingerprint,
            expected_revision=traditional.start_revision,
            max_steps=8,
        ),
    )
    expected = replay.finish(CONTEXT, traditional.request.id).snapshot
    engine = service.sessions.kw["bind"]

    def no_replay(conn, cursor, sql, *args):
        assert "agent_messages.payload" not in sql.lower()
        assert "usage_coverage_manifests" not in sql.lower()

    event.listen(engine, "before_cursor_execute", no_replay)
    try:
        saved = service.capture(CONTEXT, target).receipt
        assert saved is not None and not saved.duplicate
        assert service.capture(CONTEXT, target).receipt.duplicate
        assert service.windows.reverify(saved.snapshot.request.id) == saved.snapshot
    finally:
        event.remove(engine, "before_cursor_execute", no_replay)
    value = saved.snapshot
    assert value.consolidation.stream == stream
    assert not value.request.manifests and not value.window.manifests
    assert value.window.cells == expected.window.cells
    for field in (
        "recorded_microseconds",
        "verified_usage_microseconds",
        "covered_gpu_microseconds",
        "unknown_gpu_microseconds",
        "uncovered_gpu_microseconds",
        "coverage",
    ):
        assert getattr(value.window, field) == getattr(expected.window, field)
    assert value.window.recorded_microseconds == 30_000_000
    assert "consolidation" not in expected.model_dump(mode="json")
    assert "consolidated_source" not in capture_day_provenance(expected).model_dump(mode="json")
    if expected.window.prefix_checkpoint is None:
        assert "prefix_checkpoint" not in capture_day_provenance(expected).model_dump(mode="json")
    header = capture_day_provenance(value)
    assert header.consolidated_source.evidence_fingerprint == value.consolidation.fingerprint
    assert len(canonical_trace(header).encode()) < 65536
    status = CompletedBuildMaintenance(service.sessions).inspect(
        SealCompletedBuild(
            plan_id=target.id,
            expected_snapshot_fingerprint=value.fingerprint,
            before=service.windows.clock(),
            timezone="UTC",
        )
    )
    assert status.state == "empty"


def test_late_ledger_change_disables_reuse_without_rewriting_the_old_day(fragments, monkeypatch):
    from aris.core.contracts import DomainError
    from aris.modules.lyra.ledger_repo import UsageLedgerRepository
    from aris.modules.lyra.weekly_from_daily import DailyWindowReference
    from tests.test_ledger_window_reading import reverse
    from tests.test_resource_telemetry import put, resource_batch

    service, target, state, _ = finalized_day(fragments, monkeypatch)
    original = service.capture(CONTEXT, target).receipt.snapshot
    with service.sessions() as db:
        repo = UsageLedgerRepository(db)
        head = repo.head(target.query.node_id)
        entry = repo.revision(target.query.node_id, head.revision)
    reverse(service, entry, head, service.windows.clock())
    reference = DailyWindowReference(
        snapshot_id=original.request.id, snapshot_fingerprint=original.fingerprint
    )
    revision = target.model_copy(update={"id": uuid4()})
    # Subsequent traffic exceeds the journal's 4096-envelope tail budget.
    later = resource_batch(seq=5000, observed_at=target.query.end_at + timedelta(minutes=5))
    assert put(state.ledger[4], later).status_code == 200
    assert service.capture(CONTEXT, revision).state == "unavailable"
    attempt = service.capture(CONTEXT, revision, revision_of=reference)
    assert attempt.state == "refreshing" and attempt.refreshed == 1
    assert service.saved_day(revision) is None
    attempt = service.capture(CONTEXT, revision, revision_of=reference)
    assert attempt.state == "saved" and attempt.refreshed == 0
    assert attempt.receipt.snapshot.window.verified_usage_microseconds == 0
    assert attempt.receipt.snapshot.window.source == original.window.source
    assert len(attempt.receipt.snapshot.consolidation.refreshes) == 1
    assert service.capture(CONTEXT, revision, revision_of=reference).receipt.duplicate
    assert service.windows.reverify(attempt.receipt.snapshot.request.id) == attempt.receipt.snapshot
    assert service.windows.reverify(original.request.id) == original
    with pytest.raises(DomainError, match="Original day reference differs"):
        service.capture(
            CONTEXT,
            revision,
            revision_of=reference.model_copy(update={"snapshot_fingerprint": "f" * 64}),
        )
    # A delayed edge sample could change verified short gaps across midnight.
    late = resource_batch(seq=5001, observed_at=target.query.end_at + timedelta(seconds=20))
    assert put(state.ledger[4], late).status_code == 200
    assert (
        service.capture(
            CONTEXT, target.model_copy(update={"id": uuid4()}), revision_of=reference
        ).state
        == "unavailable"
    )


@pytest.mark.parametrize("kind", ["later_day", "late_day", "gap"])
def test_source_tail_uses_metadata_and_never_skips_late_packets_or_sequence_gaps(
    fragments, monkeypatch, kind
):
    from tests.test_resource_telemetry import put, resource_batch

    service, target, state, _ = finalized_day(fragments, monkeypatch)
    payload = resource_batch(
        seq=12 if kind == "gap" else 11,
        observed_at=target.query.end_at + timedelta(seconds=-5 if kind == "late_day" else 5),
    )
    payload["resources"]["compute"].update(reported_processes=0, gpus=[])
    assert put(state.ledger[4], payload).status_code == 200

    def no_payload(conn, cursor, sql, *args):
        assert "agent_messages.payload" not in sql.lower()

    engine = service.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", no_payload)
    try:
        outcome = service.capture(CONTEXT, target)
    finally:
        event.remove(engine, "before_cursor_execute", no_payload)
    if kind == "later_day":
        assert outcome.state == "saved"
        assert outcome.receipt.snapshot.consolidation.source_tails[-1].next_after_seq == 11
        from sqlalchemy import delete

        from aris.modules.vega.models import AgentMessage

        with service.sessions.begin() as db:
            db.execute(delete(AgentMessage))
        assert (
            service.windows.reverify(outcome.receipt.snapshot.request.id)
            == outcome.receipt.snapshot
        )
    else:
        assert outcome.state == "unavailable" and outcome.receipt is None


def test_revision_protects_the_published_days_verified_prefix(fragments, monkeypatch):
    from aris.modules.lyra.source_prefix_schemas import AdvanceSourcePrefix
    from aris.modules.lyra.source_prefix_service import SourcePrefixService
    from aris.modules.lyra.weekly_from_daily import DailyWindowReference
    from aris.modules.vega.usage_archive_service import VegaUsageArchive

    service, target, state, stream = finalized_day(fragments, monkeypatch, days_after=1)
    trace = stream.plan.configuration.trace
    prefixes = SourcePrefixService(
        service.sessions,
        state.service.attestations,
        configuration=trace,
        clock=service.windows.clock,
    )
    prefix = prefixes.advance(
        CONTEXT,
        AdvanceSourcePrefix(
            id=uuid4(), expected_configuration_fingerprint=trace.fingerprint, limit=1
        ),
    ).reference()
    assert (
        stream.plan.request.prefix_checkpoint is None
        and prefix.max_observed_at < target.query.start_at
    )
    replay = CoverageBuildService(
        service.windows.coverage, service.windows, clock=service.windows.clock
    )
    plan = replay.admit_current(CONTEXT, target.model_copy(update={"prefix_checkpoint": prefix}))
    replay.advance_batch(
        CONTEXT,
        AdvanceCoverageBuildBatch(
            id=plan.request.id,
            expected_plan_fingerprint=plan.fingerprint,
            expected_revision=plan.start_revision,
            max_steps=8,
        ),
    )
    original = replay.finish(CONTEXT, plan.request.id).snapshot
    floors = []
    protect = VegaUsageArchive.protect_source_in_transaction

    def observe(archive, db, source, *, after_seq=None):
        floors.append(after_seq)
        return protect(archive, db, source, after_seq=after_seq)

    monkeypatch.setattr(VegaUsageArchive, "protect_source_in_transaction", observe)
    result = service.capture(
        CONTEXT,
        target.model_copy(update={"id": uuid4()}),
        revision_of=DailyWindowReference(
            snapshot_id=original.request.id, snapshot_fingerprint=original.fingerprint
        ),
    )
    assert result.state == "saved" and floors == [prefix.last_seq]
    assert result.receipt.snapshot.window.source == original.window.source


def test_refresh_progress_commits_small_batches_and_resumes_without_repeating_sources(
    fragments, monkeypatch
):
    from aris.modules.lyra.ledger_repo import UsageLedgerRepository
    from tests.test_ledger_segments import measurement
    from tests.test_ledger_window_reading import reverse

    service, target, state, _ = finalized_day(fragments, monkeypatch)
    with service.sessions() as db:
        repo = UsageLedgerRepository(db)
        head = repo.head(target.query.node_id)
        original = repo.revision(target.query.node_id, head.revision)
    later, fixed_head = measurement(
        service, original, head, service.windows.clock(), start=NOW + timedelta(seconds=40)
    )
    first = ConsolidatedDayService(service.windows, refresh_limit=1).capture(CONTEXT, target)
    assert first.state == "refreshing" and first.refreshed == 1
    reverse(service, later, fixed_head, service.windows.clock())
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 0
    second = ConsolidatedDayService(service.windows, refresh_limit=1).capture(CONTEXT, target)
    assert second.state == "saved" and second.refreshed == 1
    assert len(second.receipt.snapshot.consolidation.refreshes) == 2
    assert second.receipt.snapshot.window.ledger == fixed_head
    assert service.windows.reverify(second.receipt.snapshot.request.id) == second.receipt.snapshot


def test_historical_revision_checkpoints_a_slow_fragment_before_node_contention(
    fragments, monkeypatch
):
    from aris.core.contracts import DomainError
    from aris.modules.lyra import consolidated_day_service, window_snapshot_service
    from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
    from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
    from aris.modules.lyra.ledger_repo import UsageLedgerRepository
    from aris.modules.lyra.weekly_from_daily import DailyWindowReference
    from tests.test_ledger_segments import measurement

    service, target, _, _ = finalized_day(fragments, monkeypatch)
    original = service.capture(CONTEXT, target).receipt.snapshot
    reference = DailyWindowReference(
        snapshot_id=original.request.id, snapshot_fingerprint=original.fingerprint
    )
    count_fragments = select(func.count()).select_from(CoverageFragmentRow)
    with service.sessions() as db:
        ledger = UsageLedgerRepository(db)
        head = ledger.head(target.query.node_id)
        entry = ledger.revision(target.query.node_id, head.revision)
        original_count = db.scalar(count_fragments)
    _, fixed_head = measurement(
        service, entry, head, service.windows.clock(), start=NOW + timedelta(seconds=40)
    )
    revision = target.model_copy(update={"id": uuid4()})
    service.windows.timeout_ms = 12000
    record = CoverageFragmentService.record_in_transaction
    elapsed = 0

    def slow_record(*args, **kwargs):
        nonlocal elapsed
        receipt = record(*args, **kwargs)
        elapsed += 7
        return receipt

    def capture():
        return ConsolidatedDayService(service.windows).capture(
            CONTEXT, revision, revision_of=reference
        )

    # Two seven-second fragments exceed one worker transaction. Advance the
    # application clock instead of sleeping, while retaining real DB transactions.
    with monkeypatch.context() as patch:
        patch.setattr(CoverageFragmentService, "record_in_transaction", slow_record)
        patch.setattr(consolidated_day_service, "monotonic", lambda: monotonic() + elapsed)
        patch.setattr(window_snapshot_service, "monotonic", lambda: monotonic() + elapsed)
        first = capture()
        assert first.state == "refreshing" and first.refreshed == 1
        with service.sessions() as blocker:
            assert blocker.scalar(count_fragments) == original_count + 1
            if blocker.get_bind().dialect.name == "postgresql":
                UsageLedgerRepository(blocker).lock("node", target.query.node_id)
                with pytest.raises(DomainError, match="database") as waiting:
                    capture()
                assert waiting.value.code == "RETRYABLE_DATABASE_ERROR"
        second = capture()
        assert second.state == "refreshing" and second.refreshed == 1

    saved = capture()
    assert saved.state == "saved" and saved.refreshed == 0
    assert saved.receipt.snapshot.window.ledger == fixed_head
    assert len(saved.receipt.snapshot.consolidation.refreshes) == 2
    assert capture().receipt.duplicate
    with service.sessions() as db:
        assert db.scalar(count_fragments) == original_count + 2


@pytest.mark.parametrize("wait_for_stream", (False, True))
def test_postgresql_duplicate_consolidation_retries_without_duplicate_results(
    fragments, monkeypatch, wait_for_stream
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from aris.core.contracts import DomainError

    service, target, _, _ = finalized_day(fragments, monkeypatch)
    if service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL repeatable snapshot and unique insertion race")
    barrier = Barrier(2)

    def capture_once():
        barrier.wait(timeout=5)
        for _ in range(3):
            try:
                return service.capture(
                    CONTEXT,
                    target,
                    wait_for_stream_until=service.windows.clock() + timedelta(minutes=5)
                    if wait_for_stream
                    else None,
                )
            except DomainError as error:
                assert error.code == "RETRYABLE_DATABASE_ERROR"
        pytest.fail("Concurrent consolidation could not settle")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(lambda _: capture_once(), range(2)))
    assert all(result.state == "saved" for result in outcomes)
    assert {result.receipt.duplicate for result in outcomes} == {False, True}
    assert outcomes[0].receipt.snapshot == outcomes[1].receipt.snapshot
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 1


def test_incomplete_or_legacy_build_never_becomes_a_fake_consolidated_success(
    fragments, monkeypatch
):
    service, target, state, _ = finalized_day(fragments, monkeypatch)
    build = CoverageBuildService(
        service.windows.coverage, service.windows, clock=service.windows.clock
    )
    build.admit_current(CONTEXT, target)
    assert service.capture(CONTEXT, target).state == "unavailable"
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 0
        assert db.scalar(select(func.count()).select_from(UsageCoverageManifestRow)) == 0
        before = target.model_copy(
            update={"query": target.query.model_copy(update={"end_at": service.windows.clock()})}
        )
        assert service.prepare_in_transaction(db, before, deadline=monotonic() + 10) is None


def test_consolidated_day_detail_exit_keeps_its_rollup_and_compact_source(fragments, monkeypatch):
    from aris.core.contracts import DomainError
    from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
    from aris.modules.lyra.day_detail_repo import DayDetailRepository
    from aris.modules.lyra.day_detail_schemas import DayDetailMaintenanceContext, DayDetailTarget
    from aris.modules.lyra.day_detail_service import DayDetailMaintenance
    from aris.modules.lyra.week_retention_work_schemas import RetentionStep, WeekRetentionRequest
    from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
    from aris.modules.lyra.weekly_from_daily import DailyWindowReference, WeeklyFromDailyReader
    from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
    from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
    from tests.test_recorded_usage import reading_service

    service, target, state, _ = finalized_day(fragments, monkeypatch)
    saved = service.capture(CONTEXT, target).receipt.snapshot
    _, actor, _, _ = reading_service(state.ledger)
    rollup = WeeklyFromDailyReader(service.windows.reader).save_day(
        actor,
        target.query,
        DailyWindowReference(snapshot_id=saved.request.id, snapshot_fingerprint=saved.fingerprint),
    )
    week = target.query.start_at.date()
    week = week - timedelta(days=week.weekday())
    now = max(service.windows.clock(), target.query.end_at + timedelta(days=21))
    plan_id = uuid4()
    work = WeekRetentionWorkService(service.sessions, (plan_id,), enabled=True, clock=lambda: now)
    request = WeekRetentionRequest(
        plan_id=plan_id,
        definition_fingerprint="a" * 64,
        source=UsageArchiveHeadQuery(
            agent_id=state.service.configuration.trace.agent_id, node_id=target.query.node_id
        ),
        week=week,
        report_fingerprint="b" * 64,
    )
    work.register(request)
    work.run_once(
        lambda _: RetentionStep(
            state="ready", stage="details", detail={"proof_day_index": 7, "detail_day_index": 0}
        )
    )
    claim = work.claim()
    detail = DayDetailTarget(
        work_id=request.id,
        node_id=target.query.node_id,
        week=week,
        timezone="UTC",
        build_plan_id=target.id,
        snapshot_id=saved.request.id,
        expected_snapshot_fingerprint=saved.fingerprint,
        expected_rollup_fingerprint=rollup.fingerprint,
        expected_report_fingerprint=request.report_fingerprint,
    )
    maint = DayDetailMaintenance(service.sessions, (plan_id,), enabled=True, clock=lambda: now)
    context = DayDetailMaintenanceContext(
        request_id="consolidated-day-detail-exit", lease_token=claim.lease_token
    )
    with service.sessions.begin() as db:
        result = maint.retire_in_transaction(db, context, detail)
        assert not result.duplicate
    with service.sessions() as db:
        header = DayDetailRepository(db).provenance(saved.request.id)
        assert header.consolidated_source.build_plan_id == target.id
        assert (
            DailyUsageRollupRepository(db).get(target.query.node_id, (saved.request.id,))[
                saved.request.id
            ]
            == rollup
        )
        with pytest.raises(DomainError) as expired:
            UsageWindowRepository(db).get(saved.request.id)
        assert expired.value.code == "USAGE_DETAIL_EXPIRED"
    status = CompletedBuildMaintenance(service.sessions).inspect(
        SealCompletedBuild(
            plan_id=target.id,
            expected_snapshot_fingerprint=saved.fingerprint,
            before=now,
            timezone="UTC",
        )
    )
    assert status.state == "empty"


def test_day_refresh_recognizes_only_node_lock_timeout_and_rolls_back(fragments, monkeypatch):
    from sqlalchemy.exc import DBAPIError

    from aris.core.contracts import DomainError
    from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
    from aris.modules.lyra.coverage_fragment_service import FragmentLedgerBusy
    from aris.modules.lyra.ledger_repo import UsageLedgerRepository
    from tests.test_ledger_segments import measurement

    service, target, _, _ = finalized_day(fragments, monkeypatch)
    with service.sessions() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("Requires an independent PostgreSQL transaction holding the node gate")
        ledger = UsageLedgerRepository(db)
        head = ledger.head(target.query.node_id)
        entry = ledger.revision(target.query.node_id, head.revision)
        count = select(func.count()).select_from(CoverageFragmentRow)
        before = db.scalar(count)
    _, fixed = measurement(
        service, entry, head, service.windows.clock(), start=NOW + timedelta(seconds=40)
    )

    def capture():
        return service.capture(
            CONTEXT, target, wait_for_stream_until=service.windows.clock() + timedelta(minutes=2)
        )

    with service.sessions() as blocker:
        UsageLedgerRepository(blocker).lock("node", target.query.node_id)
        with pytest.raises(FragmentLedgerBusy) as busy:
            capture()
        assert busy.value.code == "RETRYABLE_DATABASE_ERROR"
        assert blocker.scalar(count) == before
        assert blocker.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 0

    class Cancelled(Exception):
        sqlstate = "57014"

    def cancel(*args, **kwargs):
        raise DBAPIError(None, None, Cancelled())

    with monkeypatch.context() as patch:
        patch.setattr(UsageLedgerRepository, "lock", cancel)
        with pytest.raises(DomainError) as cancelled:
            capture()
        assert cancelled.value.code == "RETRYABLE_DATABASE_ERROR"
        assert not isinstance(cancelled.value, FragmentLedgerBusy)
    saved = capture()
    assert saved.state == "saved" and saved.refreshed == 2
    assert saved.receipt.snapshot.window.ledger == fixed
    assert capture().receipt.duplicate
    with service.sessions() as db:
        assert db.scalar(count) == before + 2
