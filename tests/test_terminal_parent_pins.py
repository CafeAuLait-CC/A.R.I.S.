"""Typed and independent SQL proof agree only on a whole insufficient parent."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from time import monotonic
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from aris.core.events import DomainEvent
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.stable_dispatch_repo import StableDispatchRepository
from aris.modules.lyra.terminal_layouts import (
    terminal_insufficient_layout,
    terminal_insufficient_parent,
)
from aris.modules.lyra.trace_recording_pins import recording_needs_retired_trace_in_transaction
from tests.test_terminal_layouts import (
    admin_state,
    blockage,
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


def migration(db):
    path = Path("migrations/versions/0100_terminal_parent_trace_pins.py")
    spec = spec_from_file_location("terminal_parent100_test", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    helpers = module.helpers()
    helpers.pg = lambda: db.get_bind().dialect.name == "postgresql"
    return module, helpers


def sql_terminal(db, key):
    module, helpers = migration(db)
    return bool(
        db.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM usage_stable_window_plans p WHERE p.key=:key AND "
                + module.terminal_parent(helpers)
                + ")"
            ),
            {"key": key},
        )
    )


def retired_pin(pipeline, plan):
    with pipeline.sessions() as db:
        return recording_needs_retired_trace_in_transaction(
            db, (plan.latest.window.reference.record_id,), deadline=monotonic() + 10
        )


def test_real_parent_requires_original_blocked_proof_before_both_guards_release(stable_pipeline):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    with pipeline.sessions() as db:
        assert not sql_terminal(db, plan.key)
    assert retired_pin(pipeline, plan)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, original_event = blockage(pipeline, plan)
    assert terminal_insufficient_parent(plan, attempt, original_event)
    with pipeline.sessions() as db:
        assert sql_terminal(db, plan.key)
    assert not retired_pin(pipeline, plan)
    assert pipeline.plans.progress(plan.key) == plan
    assert dispatcher.status(plan.key) == attempt


def test_qualified_parent_and_only_insufficient_small_windows_remain_sql_pinned(
    stable_pipeline, monkeypatch
):
    pipeline = stable_pipeline[0]
    method = StableResidencyLayoutMethod(max_intervals=1)
    pipeline.plans.evidence.method = method
    pipeline.configuration = pipeline.configuration.model_copy(update={"method": method})
    plan, dispatcher, selection = closed_plan(pipeline, after=16)
    assert plan.witness.parent_run.intervals == plan.witness.formation.minimum_intervals
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, original_event = blockage(pipeline, plan)
    assert terminal_insufficient_layout(plan, attempt, original_event)
    assert not terminal_insufficient_parent(plan, attempt, original_event)
    with pipeline.sessions() as db:
        assert not sql_terminal(db, plan.key)
    assert retired_pin(pipeline, plan)


def test_database_guard_rejects_bad_original_actor_code_payload_and_microsecond_time(
    stable_pipeline,
):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, original_event = blockage(pipeline, plan)
    from datetime import timedelta

    for kind in ("actor", "code", "payload_type", "payload_extra", "time"):
        with pipeline.sessions.begin() as db:
            savepoint = db.begin_nested()
            id = uuid4()
            state = attempt.model_copy(update={"version": attempt.version + 1, "event_id": id})
            if kind == "code":
                state = state.model_copy(update={"last_error_code": "RETRYABLE_DATABASE_ERROR"})
            payload = {
                "layout_key": plan.key,
                "version": state.version,
                "plan_version": plan.version,
                "failures": state.failures,
                "code": state.last_error_code,
                "available_at": state.available_at.isoformat(),
                "quota_usage_available": 0 if kind == "payload_type" else False,
            }
            if kind == "payload_extra":
                payload["unverified"] = True
            fields = {c.name: getattr(original_event, c.name) for c in DomainEvent.__table__.c}
            db.add(
                DomainEvent(
                    **{
                        **fields,
                        "event_id": str(id),
                        "aggregate_version": state.version,
                        "actor": "untrusted-producer" if kind == "actor" else "system:lyra",
                        "payload": payload,
                        "recorded_at": state.updated_at + timedelta(microseconds=1)
                        if kind == "time"
                        else state.updated_at,
                    }
                )
            )
            db.flush()
            StableDispatchRepository(db).put(state, attempt)
            db.flush()
            assert not sql_terminal(db, plan.key), kind
            stored_event = db.get(DomainEvent, str(id))
            assert not terminal_insufficient_parent(plan, state, stored_event), kind
            savepoint.rollback()
            assert sql_terminal(db, plan.key)
    assert pipeline.plans.progress(plan.key) == plan
    assert dispatcher.status(plan.key) == attempt


def test_empty_terminal_guard_migration_round_trip_preserves_original_guards(
    database_url, monkeypatch
):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    command.downgrade(config, "0099")
    command.upgrade(config, "head")
    command.check(config)
