from datetime import timedelta
from threading import Event, Thread
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import event

from aris.apps.composition.current_coverage import build_current_coverage
from aris.apps.composition.lyra import build_lyra_components
from aris.apps.worker.current_coverage import CurrentCoverageRunner
from aris.core.db_wakeup import DatabaseWorkListener
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.current_coverage_service import (
    CurrentCoverageCoordinator,
    CurrentCoverageRuntimeConfig,
)
from aris.modules.lyra.recording_job_service import RecordingJobService
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.retention_repo import RetentionRepository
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
    ledger,
    next_source,
    partition_recording,
)
from tests.test_recording_jobs import LIMITS
from tests.test_stable_recording_worker import stable_config
from tests.test_usage_ledger import POST

__all__ = [
    "admin_state",
    "adjustments",
    "closed",
    "consumer",
    "coverage",
    "derivations",
    "fragments",
    "history_state",
    "ledger",
    "partition_recording",
]


def coordinator(capture):
    config = CurrentCoverageRuntimeConfig(
        enabled=True,
        timezone="UTC",
        start_day=NOW.date(),
        nodes=(capture.coverage.configuration,),
        settlement_method_fingerprint=StableResidencyLayoutMethod(max_intervals=3).fingerprint,
    )
    return CurrentCoverageCoordinator(
        capture.sessions, config, (CoverageStreamService(capture),), clock=capture.coverage.clock
    )


def test_unrelated_legacy_queue_does_not_stall_current_source_capture(fragments):
    capture, state = fragments
    work = coordinator(capture)
    jobs = RecordingJobService(
        capture.sessions, state.writer, limits=LIMITS, clock=state.service.clock
    )
    jobs.enqueue(POST, state.incoming)
    advanced = work.run_once()
    assert advanced["state"] == "advanced" and advanced["revision"] == 1
    assert jobs.exact(state.incoming.id).state == "queued"
    saved = work.services["node-a"].exact(UUID(advanced["stream_id"]))
    assert saved.position.max_observed_at == NOW + timedelta(seconds=40)
    assert not saved.position.quota_usage_available


def test_measurement_queue_settles_before_current_day_capture(partition_recording, monkeypatch):
    state = partition_recording
    runtime = stable_config(state)
    graph = build_lyra_components(state[0].sessions, runtime, clock=lambda: state[4]["now"])
    with monkeypatch.context() as patch:
        patch.setattr(graph.pump.jobs, "claim", lambda *args, **kwargs: None)
        assert graph.run_once()["source"]["state"] == "prepared"
        assert graph.run_once()["source"]["state"] == "prepared"
    source = graph.pump.pipelines[0].configuration
    node = ProcessingCoverageConfiguration(
        method="indexed_sampled_residency_edges",
        trace=source.trace,
        recording=source.recording,
        gpu_uuids=("GPU-a",),
    )
    config = CurrentCoverageRuntimeConfig(
        enabled=True,
        timezone="UTC",
        start_day=NOW.date(),
        nodes=(node,),
        settlement_method_fingerprint=runtime.method.fingerprint,
    )
    work = build_current_coverage(state[0].sessions, config, clock=lambda: state[4]["now"])
    waiting = work.run_once()
    assert waiting["state"] == "waiting_recording"
    for _ in range(6):
        graph.run_once()
    advanced = work.run_once()
    assert advanced["state"] == "advanced" and advanced["revision"] == 1


def test_day_handoff_registers_successor_before_releasing_old_floor(fragments, monkeypatch):
    capture, state = fragments
    state.writer.record(POST, state.incoming)
    work = coordinator(capture)
    first = work.run_once()
    second = work.run_once()
    assert first["revision"] == 1 and second["revision"] == 2
    node = capture.coverage.configuration
    next_day = NOW.date() + timedelta(days=1)
    successor = coverage_day_id(node.fingerprint, coverage_day_query("node-a", next_day, "UTC"))
    next_source(state, 86410)
    original = CoverageStreamRepository.append_step
    checked = []

    def guarded(repo, value):
        if value.covered_until == coverage_day_query("node-a", NOW.date(), "UTC").end_at:
            with capture.sessions() as db:
                assert successor in RetentionRepository(db).pending_coverage_stream_ids(
                    "node-a", 65
                )
            checked.append(True)
        return original(repo, value)

    with monkeypatch.context() as patch:
        patch.setattr(CoverageStreamRepository, "append_step", guarded)
        ended = work.run_once()
    assert (
        checked
        and ended["processed_until"]
        == coverage_day_query("node-a", NOW.date(), "UTC").end_at.isoformat()
    )
    restarted = coordinator(capture).run_once()
    assert restarted["stream_id"] == str(successor)


def test_current_companion_waits_without_sql_then_stops_promptly(fragments):
    capture, state = fragments
    state.writer.record(POST, state.incoming)
    work = coordinator(capture)
    runner = CurrentCoverageRunner(work)
    stop, emitted = Event(), Event()
    statements = []

    def queried(conn, cursor, statement, *args):
        statements.append(statement)

    engine = capture.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", queried)
    thread = Thread(target=runner.run, args=(stop.is_set, lambda value: emitted.set()))
    thread.start()
    try:
        assert emitted.wait(5)
        before = len(statements)
        assert not stop.wait(0.2)
        assert len(statements) == before
    finally:
        stop.set()
        runner.notify()
        thread.join(timeout=3)
        event.remove(engine, "before_cursor_execute", queried)
        assert not thread.is_alive()


def test_fair_drain_continues_other_node_backlog_after_an_idle_last_slot():
    due = NOW + timedelta(days=1)
    reports = iter(
        [
            {"made_progress": True, "next_due_at": due.isoformat()},
            {"made_progress": False, "next_due_at": due.isoformat()},
            {"made_progress": True, "next_due_at": due.isoformat()},
            {"made_progress": False, "next_due_at": due.isoformat()},
            {"made_progress": False, "next_due_at": due.isoformat()},
            {"made_progress": False, "next_due_at": due.isoformat()},
        ]
    )
    work = SimpleNamespace(
        config=SimpleNamespace(nodes=("a", "b")), clock=lambda: NOW, run_once=lambda: next(reports)
    )
    runner = CurrentCoverageRunner(work, max_steps=4)
    first, first_due = runner.drain()
    assert first["made_progress"] and first_due == NOW
    second, second_due = runner.drain()
    assert not second["made_progress"] and second_due == due


def test_recording_hints_are_opt_in_and_stop_when_the_pump_is_idle(
    partition_recording, monkeypatch
):
    state = partition_recording
    config = stable_config(state)
    graph = build_lyra_components(state[0].sessions, config, clock=lambda: state[4]["now"])
    hints = []
    monkeypatch.setattr(
        "aris.apps.composition.lyra.notify_database_work",
        lambda db, channel, payload: hints.append((channel, payload)),
    )
    graph.run_once()
    assert not hints
    for _ in range(7):
        graph.run_once(coverage_hints=True)
    assert hints and set(hints) == {("aris_coverage_progress", "changed")}
    before = len(hints)
    graph.run_once(coverage_hints=True)
    assert len(hints) == before


def test_postgresql_recording_commit_wakes_current_day_companion(partition_recording):
    state = partition_recording
    sessions = state[0].sessions
    engine = sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires real PostgreSQL LISTEN/NOTIFY")
    runtime = stable_config(state)
    graph = build_lyra_components(sessions, runtime, clock=lambda: state[4]["now"])
    source = graph.pump.pipelines[0].configuration
    node = ProcessingCoverageConfiguration(
        method="indexed_sampled_residency_edges",
        trace=source.trace,
        recording=source.recording,
        gpu_uuids=("GPU-a",),
    )
    config = CurrentCoverageRuntimeConfig(
        enabled=True,
        timezone="UTC",
        start_day=NOW.date(),
        nodes=(node,),
        settlement_method_fingerprint=runtime.method.fingerprint,
    )
    runner = CurrentCoverageRunner(
        build_current_coverage(sessions, config, clock=lambda: state[4]["now"])
    )
    runner.listener = DatabaseWorkListener(
        engine.url.render_as_string(hide_password=False),
        "aris_coverage_progress",
        frozenset({"changed"}),
        runner.notify,
    )
    stop, ready, progress, idle_ready = Event(), Event(), Event(), Event()
    failures = []

    def emit(value):
        if value.get("state") == "database_work_listener_ready":
            ready.set()
        if value.get("state") == "current_coverage_retry":
            failures.append(value)
        if any(
            isinstance(plan, dict) and plan.get("state") == "waiting_source"
            for plan in value.get("plans", [])
        ):
            idle_ready.set()
        if any(
            isinstance(plan, dict) and plan.get("revision", 0) >= 1
            for plan in value.get("plans", [])
        ):
            progress.set()

    thread = Thread(target=runner.run, args=(stop.is_set, emit))
    thread.start()
    try:
        assert ready.wait(5)
        assert idle_ready.wait(5)
        graph.run_once(coverage_hints=True)
        graph.run_once(coverage_hints=True)
        assert progress.wait(10), failures
        assert not failures
    finally:
        stop.set()
        runner.notify()
        thread.join(timeout=5)
        assert not thread.is_alive()
