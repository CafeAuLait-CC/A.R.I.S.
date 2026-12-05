"""Real candidate batches remain bounded under generic plans and slow round trips."""

import json
import os
from time import monotonic, sleep
from uuid import UUID

import pytest
from sqlalchemy import event, select, text

from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_capsule_pins import retained_derivation_source_pin
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository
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
    reason="native PostgreSQL prepared-plan and network-latency contract",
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
def test_real_common16_and_exact_positive4_survive_100ms_generic_roundtrips(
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
    engine = schedules.sessions.kw["bind"]
    assert engine.dialect.name == "postgresql" and capsules.discover() == 1
    with schedules.sessions() as db:
        work_id = UUID(db.scalar(select(TraceCapsuleWorkRow.work_id)))
        initial = TraceCapsuleRepository(db).candidates(work_id, 0)
        assert len(initial) == 16
        ids = tuple(id for id, _, _ in initial)
        driver = db.connection().connection.driver_connection
        old_threshold = driver.prepare_threshold
        old_mode = db.scalar(text("SHOW plan_cache_mode"))
        driver.prepare_threshold = 5
        db.execute(text("SELECT set_config('plan_cache_mode','force_generic_plan',false)"))
        for _ in range(7):
            assert not TraceRetirementWorkRepository(db).blocked_ids(ids)
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM pg_prepared_statements WHERE generic_plans>0 "
                    "AND statement LIKE '%JOIN usage_stable_window_acceptances%'"
                )
            )
            > 0
        )
        db.commit()
    profiles = []
    try:
        for limit in (4, 16):
            with schedules.sessions() as db:
                work = TraceCapsuleRepository(db).work(work_id)
                candidates = TraceCapsuleRepository(db).candidates(work_id, work.after_revision)
                assert len(candidates) == 16
                originals = TraceRetirementRepository(db).get_many(tuple(x[0] for x in candidates))
                plan = next(iter(originals.values())).plan
                ranges = [
                    (v.provenance.before.after_seq + 1, v.provenance.position.after_seq)
                    for v in originals.values()
                ]
                broad = retained_derivation_source_pin(
                    db,
                    agent_id=plan.source.agent_id,
                    node_id=plan.source.node_id,
                    first_seq=min(x[0] for x in ranges),
                    last_seq=max(x[1] for x in ranges),
                )
                assert broad is (limit == 4)
                expected = set()
                before = {
                    UUID(r.record_id): r.canonical_receipt
                    for r in db.scalars(select(TraceRetirementRow))
                }
                for id, _, _ in candidates[:limit]:
                    value = originals[id]
                    assert any(
                        checkpoint is not None and checkpoint.open_runs
                        for checkpoint in (
                            value.provenance.before.residency,
                            value.provenance.position.residency,
                        )
                    )
                    if not retained_derivation_source_pin(
                        db,
                        agent_id=plan.source.agent_id,
                        node_id=plan.source.node_id,
                        first_seq=value.provenance.before.after_seq + 1,
                        last_seq=value.provenance.position.after_seq,
                    ):
                        expected.add(id)
                if limit == 16:
                    assert len(expected) == 16
                else:
                    assert 0 < len(expected) < 4
            calls = []

            def slow_roundtrip(
                conn, cursor, statement, parameters, context, executemany, target=calls
            ):
                target.append(statement)
                sleep(0.1)

            event.listen(engine, "before_cursor_execute", slow_roundtrip)
            started = monotonic()
            try:
                outcome = capsules.run_once()
                elapsed = monotonic() - started
            finally:
                event.remove(engine, "before_cursor_execute", slow_roundtrip)
            assert outcome["state"] == "ready" and outcome["retired"] == len(expected), outcome
            assert elapsed < 10
            assert len(calls) <= (68 if limit == 4 else 52)
            assert sum(s.startswith("UPDATE usage_trace_capsule_work ") for s in calls) == 2
            with schedules.sessions() as db:
                saved = TraceCapsuleRepository(db).work(work_id)
                assert saved.after_revision == candidates[limit - 1][1] and saved.failures == 0
                after = {
                    UUID(r.record_id): r.canonical_receipt
                    for r in db.scalars(select(TraceRetirementRow))
                }
                assert {id for id in before if before[id] != after[id]} == expected
            profiles.append(
                {
                    "processed": limit,
                    "retired": len(expected),
                    "seconds": elapsed,
                    "client_sql_count": len(calls),
                    "per_roundtrip_ms": 100,
                    "generic_warmup_calls": 7,
                }
            )
    finally:
        with schedules.sessions() as db:
            db.execute(text("SELECT set_config('plan_cache_mode',:mode,false)"), {"mode": old_mode})
            driver.prepare_threshold = old_threshold
            db.commit()
    record_property("trace_capsule_latency_profiles", json.dumps(profiles, sort_keys=True))
