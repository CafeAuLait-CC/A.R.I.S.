"""A live matching source gets a finite chance to finish before cold daily replay."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select

from aris.apps.composition import daily_coverage
from aris.modules.lyra.coverage_build_schemas import completed_coverage_window_id
from aris.modules.lyra.coverage_build_service import CoverageBuildService
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.daily_rollup_models import DailyUsageRollupRow
from aris.modules.lyra.models import CoverageBuildPlanRow, UsageWindowSnapshotRow
from aris.modules.lyra.weekly_from_daily import WeeklyFromDailyReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.daily_coverage_calendar import DailyCoverageTarget
from aris.modules.nova.report_calendar import WeeklyReportPlan
from tests.test_consolidated_days import (
    adjustments,
    admin_state,
    closed,
    consumer,
    coverage,
    derivations,
    finalized_day,
    fragments,
    history_state,
    incoming,
    ledger,
    partition_recording,
)
from tests.test_recorded_usage import reading_service
from tests.test_trace_consumer import CONTEXT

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


def test_pending_day_has_zero_cold_build_or_raw_reads_then_saves_from_its_real_stream(
    fragments, monkeypatch
):
    service, request, state, partial = finalized_day(fragments, monkeypatch, complete=False)
    _, actor, _, _ = reading_service(state.ledger)
    query = request.query
    first = query.start_at.date() - timedelta(days=query.start_at.weekday())
    definition = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="fixture-stream-wait",
            report_type="usage.node",
            owner_id=actor.actor_id,
            scope={"type": "node", "id": query.node_id},
            timezone=query.timezone,
            first_week=first,
        ),
        configuration=service.windows.configuration,
        daily_rollups=True,
    )
    target = DailyCoverageTarget(
        day=query.start_at.date(),
        plan_id=request.id,
        snapshot_id=completed_coverage_window_id(request.id),
        scheduled_for=service.windows.clock() - timedelta(seconds=1),
        query=query,
    )
    reports = WeeklyFromDailyReader(service.windows.reader)

    def cold_build(**kwargs):
        raise AssertionError("A pending or complete live day must not create a cold build")

    monkeypatch.setattr(
        daily_coverage,
        "build_lyra_coverage_components",
        lambda *a, **k: SimpleNamespace(
            service=SimpleNamespace(windows=service.windows), run_once=cold_build
        ),
    )
    engine = service.sessions.kw["bind"]
    writes = []

    def no_replay(conn, cursor, sql, *args):
        assert "agent_messages" not in sql.lower()
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(sql)

    kwargs = dict(
        clock=service.windows.clock,
        prefix_proofs_per_tick=1,
        transaction_timeout_ms=30000,
        reuse_stream=True,
        wait_for_stream=True,
    )
    event.listen(engine, "before_cursor_execute", no_replay)
    try:
        pending = daily_coverage._build_day(
            service.sessions, definition, target, actor, reports, **kwargs
        )
    finally:
        event.remove(engine, "before_cursor_execute", no_replay)
    assert pending == {
        "state": "waiting_source",
        "retry_at": (target.scheduled_for + timedelta(milliseconds=30000)).isoformat(),
        "build": {"basis": "closed_incremental_coverage"},
    }
    assert not writes
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CoverageBuildPlanRow)) == 0
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 0
    final = CoverageStreamService(fragments[0]).advance(CONTEXT, incoming(partial))
    assert final.state.position.covered_until == query.end_at

    # Final consolidation may write its original snapshot/rollup, but does not
    # replay raw samples or create fixed build manifests.
    def no_raw(conn, cursor, sql, *args):
        assert "agent_messages.payload" not in sql.lower()
        assert "usage_coverage_manifests" not in sql.lower()

    event.listen(engine, "before_cursor_execute", no_raw)
    try:
        saved = daily_coverage._build_day(
            service.sessions, definition, target, actor, reports, **kwargs
        )
    finally:
        event.remove(engine, "before_cursor_execute", no_raw)
    assert (
        saved["state"] == "day_saved" and saved["build"]["basis"] == "closed_incremental_coverage"
    )
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CoverageBuildPlanRow)) == 0
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 1
        assert db.scalar(select(func.count()).select_from(DailyUsageRollupRow)) == 1
    rollup = reports.project_day(actor, target.snapshot_id, node_id=query.node_id)
    assert rollup.recorded_microseconds == 30_000_000


@pytest.mark.parametrize(
    "reason",
    (
        "no_producer",
        "deadline",
        "past_deadline",
        "no_stream",
        "rebuild",
        "existing_build",
        "wrong_config",
    ),
)
def test_missing_expired_or_unusable_live_source_preserves_original_fallback(
    fragments, monkeypatch, reason
):
    service, target, _, partial = finalized_day(
        fragments, monkeypatch, complete=False, closing_seconds=50 if reason == "rebuild" else None
    )
    if reason == "rebuild":
        state = CoverageStreamService(fragments[0]).advance(CONTEXT, incoming(partial)).state
        assert state.position.requires_rebuild
    if reason == "no_stream":
        target = target.model_copy(
            update={
                "query": target.query.model_copy(
                    update={
                        "start_at": target.query.start_at - timedelta(days=1),
                        "end_at": target.query.end_at - timedelta(days=1),
                    }
                )
            }
        )
    if reason == "existing_build":
        original = CoverageBuildService(
            service.windows.coverage, service.windows, clock=service.windows.clock
        ).admit_current(CONTEXT, target)
    if reason == "wrong_config":
        target = target.model_copy(update={"expected_configuration_fingerprint": "0" * 64})
    until = None if reason == "no_producer" else service.windows.clock() + timedelta(seconds=30)
    if reason in {"deadline", "past_deadline"}:
        until = service.windows.clock() - timedelta(seconds=int(reason == "past_deadline"))
    result = service.capture(CONTEXT, target, wait_for_stream_until=until)
    assert result.state == "unavailable" and result.receipt is None
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 0
        assert db.scalar(select(func.count()).select_from(CoverageBuildPlanRow)) == int(
            reason == "existing_build"
        )
    if reason == "existing_build":
        assert service.windows.coverage.configuration == original.configuration


@pytest.mark.parametrize("close_stream", (False, True))
def test_stopped_waiting_target_cannot_resume_when_its_stream_finishes(
    fragments, monkeypatch, close_stream
):
    from uuid import uuid4

    from aris.core.contracts import DomainError
    from aris.modules.lyra.build_abandonment_schemas import (
        AbandonCoverageBuild,
        BuildAbandonmentContext,
    )
    from aris.modules.lyra.build_abandonment_service import abandon_coverage_build_in_transaction
    from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery

    service, target, _, partial = finalized_day(fragments, monkeypatch, complete=False)
    until = service.windows.clock() + timedelta(minutes=5)
    assert service.capture(CONTEXT, target, wait_for_stream_until=until).state == "waiting_source"
    config = service.windows.configuration
    with service.sessions.begin() as db:
        stopped = abandon_coverage_build_in_transaction(
            db,
            BuildAbandonmentContext(
                actor_id=uuid4(), command_id=uuid4(), request_id="stop-waiting-day"
            ),
            AbandonCoverageBuild(
                plan_id=target.id,
                source=UsageArchiveHeadQuery(
                    agent_id=config.trace.agent_id, node_id=config.trace.node_id
                ),
                query=target.query,
                configuration_fingerprint=config.fingerprint,
            ),
            now=service.windows.clock(),
        )
    assert stopped.plan_fingerprint is None
    if close_stream:
        CoverageStreamService(fragments[0]).advance(CONTEXT, incoming(partial))
    with pytest.raises(DomainError) as denied:
        service.capture(CONTEXT, target, wait_for_stream_until=until)
    assert denied.value.code == "COVERAGE_BUILD_ABANDONED"
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageWindowSnapshotRow)) == 0
