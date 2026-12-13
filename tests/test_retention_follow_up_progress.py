"""A completed parent does not hide actual pending or failed follow-up work."""

import os
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event

from aris.core.contracts import DomainError
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from tests.test_trace_capsule_retirement import (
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


def setup_progress(verified_week, monkeypatch, on_time_weekly_recording):
    schedules, definition, _, _, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    reader = WeekRetentionWorkService(schedules.sessions, (definition.id,))
    return schedules, reader, capsules


def test_saved_followups_remain_scoped_bounded_and_distinct_from_parent_completion(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, reader, capsules = setup_progress(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    statements = []
    engine = schedules.sessions.kw["bind"]

    def observe(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().upper())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        progress = reader.recent_progress()
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert len(progress) == 1 and progress[0].work.state == "completed"
    groups = {g.group: g for g in progress[0].maintenance}
    assert groups["sampling_analysis"].completed_tasks == 2
    assert groups["usage_details"].completed_tasks == groups["usage_details"].total_tasks
    assert groups["processing_details"].total_tasks == 1
    assert groups["processing_details"].active_tasks == 1
    assert groups["processing_details"].completed_tasks == 0
    inventory = [s for s in statements if "UNION ALL" in s]
    assert len(inventory) == 1
    assert all("WORK_ID IN" in branch for branch in inventory[0].split("UNION ALL"))
    assert all(
        word not in inventory[0] for word in ("CANONICAL", "AGENT_MESSAGES", "RETIRED_COUNT")
    )
    assert len([s for s in statements if s.startswith("SELECT") and "SET_CONFIG" not in s]) == 2
    assert all(s.startswith(("SELECT", "SET TRANSACTION", "BEGIN")) for s in statements)
    assert WeekRetentionWorkService(schedules.sessions, (uuid4(),)).recent_progress() == ()
    for limit in (0, 9, True):
        with pytest.raises(ValueError):
            reader.recent_progress(limit=limit)

    now = [schedules.clock()]
    monkeypatch.setattr(capsules.traces, "clock", lambda: now[0])

    def unavailable(*args, **kwargs):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Injected source outage", 503)

    with monkeypatch.context() as patch:
        patch.setattr(capsules, "_proof", unavailable)
        for _ in range(3):
            now[0] += timedelta(seconds=31)
            assert capsules.run_once()["state"] in {"waiting", "failed"}
    failed = reader.recent_progress()[0]
    assert failed.work == progress[0].work
    groups = {g.group: g for g in failed.maintenance}
    assert groups["processing_details"].failed_tasks == 1
    assert groups["processing_details"].active_tasks == 0
    assert groups["processing_details"].next_due_at is None
    assert "Injected source outage" not in failed.model_dump_json()


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="Native simultaneous status read and committed maintenance",
)
def test_native_parent_and_followups_share_one_read_only_snapshot(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, reader, capsules = setup_progress(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    engine = schedules.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("Native simultaneous status read and committed maintenance")
    before = reader.recent_progress()[0]
    changed = False
    outcome = None

    def complete_after_parent_read(connection, cursor, statement, parameters, context, executemany):
        nonlocal changed, outcome
        if changed or not statement.startswith("SELECT usage_week_retention_work."):
            return
        changed = True
        for _ in range(8):
            state = capsules.run_once()
            assert state["state"] in {"ready", "waiting", "completed"}, state
            if state["state"] in {"waiting", "completed"}:
                outcome = state["state"]
                break
        else:
            pytest.fail("Real finite capsule task did not reach its next stable state")

    event.listen(engine, "after_cursor_execute", complete_after_parent_read)
    try:
        during = reader.recent_progress()[0]
    finally:
        event.remove(engine, "after_cursor_execute", complete_after_parent_read)
    assert changed and during == before
    after = reader.recent_progress()[0]
    assert after.work == before.work
    groups = {g.group: g for g in after.maintenance}
    assert outcome in {"waiting", "completed"}
    assert groups["processing_details"].completed_tasks == (outcome == "completed")
    assert groups["processing_details"].waiting_tasks == (outcome == "waiting")
    assert groups["processing_details"].active_tasks == 0
