"""One existing real large source fixture; no cloned log, ID or proof rows."""

import os
from time import monotonic, sleep

import pytest
from sqlalchemy import event

from aris.apps.composition.derived_log_retention import DerivedLogRetention
from tests.test_derived_log_retention import reference
from tests.test_trace_capsule_retirement import (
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
from tests.trace_capsule_budget_fixture import closed_budget_capsules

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


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="native actual32-pair remote transaction contract",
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
def test_real_32_pair_batch_fits_original_transaction_with_optional_remote_delay(
    verified_week,
    monkeypatch,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    record_property,
):
    schedules, _, _, _, capsules = closed_budget_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    retention = DerivedLogRetention(
        schedules.sessions,
        tuple(capsules.traces.plans.values()),
        enabled=True,
        clock=schedules.clock,
    )
    assert retention.discover() == 1
    key = next(iter(retention.pending))
    plan, scope, _ = retention.pending[key]
    with schedules.sessions() as db:
        groups = retention.candidates(db, scope)
    assert len(groups) >= 64, "Original fixture must produce genuine Core pairs"
    with schedules.sessions.begin() as db:
        approved = retention.reader.disposed_in_transaction(
            db, retention.proofs[key], tuple(reference(g) for g in groups[:64])
        )
    positive = tuple(g for g in groups[:64] if g.primary.metadata.record_id in approved)[:32]
    assert len(positive) == 32, "Need32 actual independent groups, never cloned rows"
    # Same real inventory/cache, with the independently proved positive page
    # first to measure the full32-delete path rather than a cheaper pinned mix.
    candidates = positive + tuple(g for g in groups if g not in positive)
    retention.pending[key] = (plan, scope, candidates)
    delay = float(os.environ.get("ARIS_DERIVED_TEST_SQL_DELAY", "0"))
    assert 0 <= delay <= 0.1
    sql = []
    commits = []
    engine = schedules.sessions.kw["bind"]

    def observe(conn, cursor, statement, *unused):
        sql.append(statement.split(None, 1)[0].upper())
        if delay:
            sleep(delay)

    def commit(conn):
        commits.append(True)
        if delay:
            sleep(delay)

    event.listen(engine, "before_cursor_execute", observe)
    event.listen(engine, "commit", commit)
    began = monotonic()
    try:
        outcome = retention.run_once()
    finally:
        elapsed = monotonic() - began
        event.remove(engine, "before_cursor_execute", observe)
        event.remove(engine, "commit", commit)
    record_property("write_batch_sql", len(sql))
    record_property("write_batch_commits", len(commits))
    record_property("write_batch_seconds", round(elapsed, 4))
    record_property("artificial_per_sql_delay", delay)
    record_property("actual_retired_groups", outcome.get("groups", 0))
    assert outcome["state"] in {"ready", "completed"}, outcome
    assert outcome.get("groups") == 32, outcome
    assert len(commits) == 1 and len(sql) <= 70
    if delay:
        assert elapsed < 9, "Original10s transaction keeps headroom; never extend deadline"
