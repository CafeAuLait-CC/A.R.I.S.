"""Export exact displayed daily totals, keeping absent values blank."""

import csv
import io

from aris.interfaces.usage.monthly_service import MonthlyUsageSummary
from aris.interfaces.usage.report import hours
from aris.interfaces.usage.service import csv_text


def monthly_usage_csv(view: MonthlyUsageSummary) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        (
            "node",
            "scope",
            "month",
            "timezone",
            "read_at",
            "day",
            "state",
            "coverage",
            "recorded_microseconds",
            "verified_gap_microseconds",
            "session_microseconds",
            "recorded_gpu_hours",
            "verified_gap_gpu_hours",
            "session_gpu_hours",
            "snapshot_id",
            "snapshot_fingerprint",
            "summary_fingerprint",
            "original_report_id",
            "original_report_fingerprint",
            "report_version",
            "publication_id",
            "publication_fingerprint",
        )
    )
    for day in view.days:
        values = (
            day.recorded_microseconds,
            day.retained_gap_microseconds,
            day.session_microseconds,
        )
        version = day.version
        writer.writerow(
            (
                csv_text(view.node_id),
                view.mode,
                view.month.isoformat(),
                csv_text(view.timezone),
                view.read_at.isoformat(),
                day.day.isoformat(),
                day.state,
                day.coverage or "",
                *(value if value is not None else "" for value in values),
                *(hours(value) if value is not None else "" for value in values),
                str(day.snapshot_id) if day.snapshot_id else "",
                day.snapshot_fingerprint or "",
                day.source_summary_fingerprint or "",
                str(day.original.id) if day.original else "",
                day.original.fingerprint if day.original else "",
                version.source if version else "",
                str(version.reference.id) if version and version.reference else "",
                version.reference.fingerprint if version and version.reference else "",
            )
        )
    return ("\ufeff" + stream.getvalue()).encode()
