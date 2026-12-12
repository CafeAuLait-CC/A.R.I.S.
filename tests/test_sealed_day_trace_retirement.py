"""A genuinely expired day tail must not become an unknown unfinished-source pin."""

from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from aris.apps.composition.coverage_day_retention import CoverageDayLogExpiry
from aris.modules.lyra.coverage_day_retirement_service import CoverageDayMaintenance
from aris.modules.lyra.pipeline_retirement_service import PipelineBatchRowMaintenance
from aris.modules.lyra.retention_repo import RetentionRepository
from tests.test_coverage_day_retirement import (
    admin_state,
    closed_day,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    verified_week,
)
from tests.test_trace_capsule_retirement import CONTEXT, closed_capsules

__all__ = [
    "admin_state",
    "closed_day",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]


@pytest.mark.parametrize("source_weekly_recording", [{"receipt_seconds": 86401}], indirect=True)
@pytest.mark.parametrize(
    "verified_week",
    [{"extra": 1, "idle_seconds": 86400, "seed_received_seconds": 86401}],
    indirect=True,
)
@pytest.mark.parametrize("closed_day", ["existing_source"], indirect=True)
def test_completed_day_leaf_exit_then_capsule_and_pipeline_keep_saved_reports(
    closed_day, on_time_weekly_recording, monkeypatch, database_url, verified_week
):
    week, captured = closed_day
    assert week is verified_week
    schedules, definition, _, _, capsules = closed_capsules(
        week, monkeypatch, on_time_weekly_recording
    )
    report = schedules.verify_daily_week(CONTEXT, definition, week[2].week)
    days = CoverageDayMaintenance(
        schedules.sessions,
        tuple(capsules.plans.values()),
        CoverageDayLogExpiry(),
        enabled=True,
        clock=lambda: schedules.clock() + timedelta(days=7),
    )
    discovered = 0
    for _ in range(8):
        discovered += days.discover()
        if not days.discovery_more:
            break
    assert discovered == 1
    assert days.run_once()["state"] == "completed"
    state = captured["state"]
    with schedules.sessions() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM usage_coverage_stream_steps WHERE id=:id"),
                {"id": str(state.position.last_step.id)},
            )
            == 0
        )
        assert state.plan.request.id not in RetentionRepository(db).pending_coverage_stream_ids(
            definition.configuration.trace.node_id, 65
        )
    assert capsules.discover() == 1
    retired = 0
    for _ in range(12):
        result = capsules.run_once()
        assert result["state"] in {"ready", "completed", "waiting"}, result
        assert result.get("reason") != "INTERNAL_ERROR", result
        retired += result["retired"]
        if result["state"] in {"completed", "waiting"}:
            break
    assert retired > 0
    pipelines = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    assert pipelines.discover() == 1
    retired_batches = 0
    for _ in range(12):
        result = pipelines.run_once()
        assert result["state"] in {"ready", "completed", "waiting"}, result
        assert result.get("reason") != "INTERNAL_ERROR", result
        retired_batches += result["retired"]
        if result["state"] in {"completed", "waiting"}:
            break
    assert retired_batches > 0
    assert schedules.verify_daily_week(CONTEXT, definition, week[2].week) == report
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    with pytest.raises(RuntimeError, match="Sealed coverage source exits prevent downgrade"):
        command.downgrade(Config("alembic.ini"), "0099")
