import csv
import io
from datetime import UTC, datetime, timedelta

from aris.intelligence.model_usage import ModelUsageGroup, ModelUsageTotals
from aris.intelligence.model_workspace_schemas import ModelUsageView
from aris.interfaces.members.model_usage_export import usage_csv


def test_csv_keeps_unknown_cost_and_truncated_groups_explicit_and_neutralizes_formulas():
    now = datetime(2026, 11, 29, tzinfo=UTC)
    totals = ModelUsageTotals(
        attempts=130,
        completed=128,
        interrupted=1,
        known_input_tokens=100,
        missing_input_reports=1,
        missing_output_reports=2,
        missing_cost_reports=130,
    )
    groups = tuple(
        ModelUsageGroup(
            protocol="chat_completions",
            model=name,
            totals=ModelUsageTotals(attempts=1, missing_cost_reports=1),
            in_progress=0,
        )
        for name in (
            '=HYPERLINK("https://evil.invalid")',
            "\t+SUM(1,2)",
            "-123",
            "@danger",
            'Normal, quoted "model"\nline',
        )
    )
    view = ModelUsageView(
        by_model=groups,
        groups_truncated=True,
        start_at=now - timedelta(days=7),
        end_at=now,
        scope="own",
        totals=totals,
        in_progress=1,
    )
    exported = usage_csv(view, now)
    rows = list(csv.DictReader(io.StringIO(exported.content.lstrip("\ufeff"))))
    assert rows[0]["attempts"] == "130" and rows[0]["in_progress"] == "1"
    assert rows[0]["known_cost_usd"] == "0" and rows[0]["complete_cost_usd"] == ""
    assert all(row["all_model_groups_included"] == "False" for row in rows)
    assert all(row["model"].startswith("'") for row in rows[1:5])
    assert rows[-1]["model"] == groups[-1].model
    assert rows[0]["missing_input_reports"] == "1" and rows[0]["missing_output_reports"] == "2"
