"""Original insufficient plans stop pinning trace bodies; real work remains protected."""

from time import monotonic

import pytest
from sqlalchemy import event

from aris.core.contracts import DomainError
from aris.modules.lyra import trace_recording_pins
from aris.modules.lyra.stable_dispatch_repo import StableDispatchRepository
from aris.modules.lyra.trace_recording_pins import recording_needs_trace_in_transaction
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository
from tests.test_terminal_layouts import (
    admin_state,
    blockage,
    changed_event,
    closed_plan,
    derivations,
    history_state,
    ledger,
    partition_recording,
    stable_pipeline,
)
from tests.test_usage_ledger import POST

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_pipeline",
]


def needs(pipeline, *plans):
    ids = tuple(plan.latest.window.reference.record_id for plan in plans)
    with pipeline.sessions() as db:
        return recording_needs_trace_in_transaction(db, ids, deadline=monotonic() + 10)


def test_original_terminal_proof_releases_only_trace_pin_and_preserves_history(stable_pipeline):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    assert needs(pipeline, plan)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, _ = blockage(pipeline, plan)
    statements = []
    engine = pipeline.sessions.kw["bind"]

    def observe(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().upper())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        assert not needs(pipeline, plan)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert all(sql.startswith("SELECT") for sql in statements)
    assert all("AGENT_MESSAGES" not in sql for sql in statements)
    assert pipeline.plans.progress(plan.key) == plan
    assert dispatcher.status(plan.key) == attempt
    # The later compact-capsule SQL policy is intentionally still conservative.
    with pipeline.sessions() as db:
        assert TraceRetirementWorkRepository(db).blocked_ids(
            (plan.latest.window.reference.record_id,)
        )


def test_real_window_and_its_dispatched_job_stay_pinned_during_handoff(
    stable_pipeline, monkeypatch
):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline, after=16)
    assert needs(pipeline, plan)
    original = TraceRetirementWorkRepository.pending_stable_keys

    def dispatch_before_snapshot(repo, ids):
        assert dispatcher.dispatch_next(POST, selection).state == "enqueued"
        return original(repo, ids)

    with monkeypatch.context() as patch:
        patch.setattr(
            TraceRetirementWorkRepository, "pending_stable_keys", dispatch_before_snapshot
        )
        assert needs(pipeline, plan)  # The plan is finished; its real job now owns the source.
    assert pipeline.plans.progress(plan.key).next_window == plan.page.total_planned_windows
    claim = pipeline.plans.jobs.claim(POST, selection=selection)
    assert pipeline.plans.jobs.execute(POST, claim).state == "completed"
    assert not needs(pipeline, plan)


def test_missing_or_changed_original_dispatch_event_never_releases_trace(
    stable_pipeline, monkeypatch
):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, original = blockage(pipeline, plan)
    for value in (None, changed_event(original, actor="untrusted-producer")):
        with monkeypatch.context() as patch:
            patch.setattr(
                StableDispatchRepository,
                "events",
                lambda self, attempts, value=value: {str(attempt.event_id): value} if value else {},
            )
            assert needs(pipeline, plan)
    assert not needs(pipeline, plan)


def test_candidate_body_and_time_budgets_fail_closed(stable_pipeline, monkeypatch):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    for field, value in (("MAX_STABLE_PLANS", 0), ("MAX_PLAN_BYTES", 0)):
        with monkeypatch.context() as patch:
            patch.setattr(trace_recording_pins, field, value)
            with pytest.raises(DomainError) as error:
                needs(pipeline, plan)
            assert error.value.code == "DEPENDENCY_UNAVAILABLE"
    with pipeline.sessions() as db:
        with pytest.raises(DomainError) as error:
            recording_needs_trace_in_transaction(
                db, (plan.latest.window.reference.record_id,), deadline=monotonic() - 1
            )
        assert error.value.code == "RETRYABLE_DATABASE_ERROR"
        for ids in ((), (plan.latest.window.reference.record_id,) * 17):
            with pytest.raises(ValueError):
                recording_needs_trace_in_transaction(db, ids, deadline=monotonic() + 10)
