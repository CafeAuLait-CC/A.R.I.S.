"""Export the same authorized aggregate; provider labels remain inert CSV text."""

import csv
import io
from datetime import UTC, datetime

from pydantic import Field

from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_usage import ModelUsageTotals
from aris.intelligence.model_workspace_schemas import ModelUsageView


class ModelUsageCSV(ModelContract):
    filename: str = Field(pattern=r"^aris-model-usage-(own|workspace)-[0-9TZ-]+\.csv$")
    content: str = Field(max_length=1048576, repr=False)


def usage_csv(value: ModelUsageView, exported_at: datetime) -> ModelUsageCSV:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        (
            "record_type",
            "scope",
            "start_utc",
            "end_utc",
            "exported_utc",
            "all_model_groups_included",
            "protocol",
            "model",
            "attempts",
            "completed",
            "failed",
            "interrupted",
            "in_progress",
            "known_input_tokens",
            "known_output_tokens",
            "missing_input_reports",
            "missing_output_reports",
            "known_cost_usd",
            "missing_cost_reports",
            "complete_cost_usd",
            "cost_basis",
        )
    )

    def row(kind: str, protocol: str, model: str, totals: ModelUsageTotals, active: int) -> None:
        def cell(text: str) -> str:
            return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text

        writer.writerow(
            (
                kind,
                value.scope,
                value.start_at.astimezone(UTC).isoformat(),
                value.end_at.astimezone(UTC).isoformat(),
                exported_at.astimezone(UTC).isoformat(),
                not value.groups_truncated,
                cell(protocol),
                cell(model),
                totals.attempts,
                totals.completed,
                totals.failed,
                totals.interrupted,
                active,
                totals.known_input_tokens,
                totals.known_output_tokens,
                totals.missing_input_reports,
                totals.missing_output_reports,
                str(totals.known_cost_usd),
                totals.missing_cost_reports,
                "" if totals.full_cost_usd is None else str(totals.full_cost_usd),
                totals.cost_basis or "unknown",
            )
        )

    row("total", "", "", value.totals, value.in_progress)
    for group in value.by_model:
        row("model", group.protocol, group.model, group.totals, group.in_progress)
    return ModelUsageCSV(
        filename=f"aris-model-usage-{value.scope}-{exported_at.astimezone(UTC):%Y%m%dT%H%M%SZ}.csv",
        content="\ufeff" + output.getvalue(),
    )
