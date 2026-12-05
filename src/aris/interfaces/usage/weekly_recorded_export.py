"""Export the saved weekly aggregates without reconstructing ledger intervals."""

import csv
import io

from aris.interfaces.usage.service import csv_text
from aris.modules.lyra.weekly_report_schemas import StoredWeeklyReport


def weekly_recorded_csv(report: StoredWeeklyReport) -> bytes:
    value = report.history
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(
        stream,
        fieldnames=(
            "record_type",
            "report_id",
            "node",
            "scope",
            "week",
            "timezone",
            "period_start_utc",
            "period_end_utc",
            "read_at",
            "saved_at",
            "ledger_revision",
            "history_fingerprint",
            "report_fingerprint",
            "source_coverage",
            "total_usage_microseconds",
            "quota_usage_available",
            "date",
            "owner_id",
            "display_name",
            "gpu_uuid",
            "gpu_models",
            "gpu_count",
            "owner_count",
            "segment_count",
            "recorded_microseconds",
        ),
    )
    writer.writeheader()
    context = {
        "report_id": str(report.id),
        "node": csv_text(value.node_id),
        "scope": report.request.mode,
        "week": report.request.week.isoformat(),
        "timezone": value.timezone,
        "period_start_utc": value.start_at.isoformat(),
        "period_end_utc": value.end_at.isoformat(),
        "read_at": value.read_at.isoformat(),
        "saved_at": report.created_at.isoformat(),
        "ledger_revision": value.snapshot.revision,
        "history_fingerprint": value.fingerprint,
        "report_fingerprint": report.fingerprint,
        "source_coverage": value.source_coverage,
        "total_usage_microseconds": value.total_usage_microseconds,
        "quota_usage_available": "false",
    }
    writer.writerow(
        context
        | {
            "record_type": "summary",
            "recorded_microseconds": value.recorded_microseconds,
            "gpu_count": value.gpu_count,
            "segment_count": value.segment_count,
        }
    )
    for day in value.days:
        writer.writerow(
            context
            | {
                "record_type": "day",
                "date": day.date.isoformat(),
                "recorded_microseconds": day.recorded_microseconds,
            }
        )
    for owner in value.owners:
        writer.writerow(
            context
            | {
                "record_type": "owner",
                "owner_id": str(owner.owner_id),
                "display_name": csv_text(
                    report.labels.get(str(owner.owner_id), str(owner.owner_id))
                ),
                "recorded_microseconds": owner.recorded_microseconds,
                "gpu_count": owner.gpu_count,
                "segment_count": owner.segment_count,
            }
        )
    for gpu in value.gpus:
        writer.writerow(
            context
            | {
                "record_type": "gpu",
                "gpu_uuid": csv_text(gpu.gpu_uuid),
                "gpu_models": csv_text(", ".join(gpu.models)),
                "recorded_microseconds": gpu.recorded_microseconds,
                "owner_count": gpu.owner_count,
                "segment_count": gpu.segment_count,
            }
        )
    return ("\ufeff" + stream.getvalue()).encode("utf-8")
