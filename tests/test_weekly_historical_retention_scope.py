import json

import pytest

from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig, main
from aris.apps.ops.weekly_retention import WeeklyRetentionConfig
from aris.core.access.admin_schemas import IdentityNamespace
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from tests.test_report_calendar import plan
from tests.test_weekly_coverage_targets import domain


def test_validation_retains_explicit_old_sources_without_scheduling_them(
    tmp_path, monkeypatch, capsys
):
    import aris.apps.ops.weekly_coverage as operator

    old = CoverageScheduleDefinition(
        calendar=plan(report_type="usage.node"), configuration=domain(), daily_rollups=True
    )
    current = old.model_copy(
        update={
            "calendar": old.calendar.model_copy(update={"namespace": "new-method-calendar"}),
            "configuration": old.configuration.model_copy(
                update={
                    "trace": old.configuration.trace.model_copy(
                        update={"consumer_id": "new-method-consumer", "source_ref": "new-method"}
                    )
                }
            ),
        }
    )
    database_url = "postgresql+psycopg://fixture@127.0.0.1/unused"
    retention_path, weekly_path = tmp_path / "retention.json", tmp_path / "weekly.json"
    retention = WeeklyRetentionConfig(database_url=database_url, plans=(old, current))
    weekly = WeeklyCoverageConfig(
        enabled=True,
        database_url=database_url,
        plans=(current,),
        weekly_retention_config=retention_path,
        report_correction_namespace=IdentityNamespace(provider="slack", namespace="fixture"),
        report_correction_plans=(old, current),
    )

    def save(path, value):
        path.write_text(json.dumps({**value.model_dump(mode="json"), "database_url": database_url}))
        path.chmod(0o600)

    monkeypatch.setattr(operator, "build_engine", lambda *_: pytest.fail("validation connected"))
    save(weekly_path, weekly)
    save(retention_path, retention)
    assert main(["--config", str(weekly_path), "--validate"]) == 0
    assert json.loads(capsys.readouterr().out)["database_accessed"] is False
    assert weekly.plans == (current,)  # Old calendars are not active scheduling plans.
    for changes in (
        {"configuration": old.configuration.model_copy(update={"gpu_uuids": ("GPU-other",)})},
        {"calendar": old.calendar.model_copy(update={"timezone": "Europe/London"})},
        {"session_occupancy": not old.session_occupancy},
    ):
        foreign = old.model_copy(update=changes)
        save(retention_path, retention.model_copy(update={"plans": (current, foreign)}))
        assert main(["--config", str(weekly_path), "--validate"]) == 2
        assert "CONFIGURATION_ERROR" in capsys.readouterr().err
