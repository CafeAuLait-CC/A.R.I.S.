"""Small, current-authorized daily totals; absent evidence stays blank."""

import csv
import io

from aris.interfaces.usage.report import hours
from aris.interfaces.usage.service import csv_text
from aris.modules.nova.coverage_schedule_reader import WeeklyDailyUsage


def weekly_daily_usage_csv(view: WeeklyDailyUsage) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        (
            "weekly_report_id",
            "node",
            "scope",
            "timezone",
            "day",
            "available",
            "coverage",
            "resident_microseconds",
            "verified_gap_microseconds",
            "session_microseconds",
            "resident_gpu_hours",
            "verified_gap_gpu_hours",
            "session_gpu_hours",
        )
    )
    for day in view.days:
        values = (
            day.verified_usage_microseconds,
            day.verified_retained_gap_microseconds,
            day.verified_session_microseconds,
        )
        writer.writerow(
            (
                str(view.id),
                csv_text(view.node_id),
                view.scope,
                csv_text(view.timezone),
                day.day.isoformat(),
                str(day.available).lower(),
                day.coverage,
                *(value if value is not None else "" for value in values),
                *(hours(value) if value is not None else "" for value in values),
            )
        )
    return ("\ufeff" + stream.getvalue()).encode()
