from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from aris.modules.reminders.recurrence import Occurrence, RecurrenceRule, next_occurrence


@pytest.mark.parametrize(
    "first,frequency,after,until,expected",
    [
        (
            datetime(2024, 3, 9, 2, 30, tzinfo=ZoneInfo("America/New_York")),
            "daily",
            datetime(2024, 3, 9, 7, 30, tzinfo=UTC),
            None,
            Occurrence(datetime(2024, 3, 11, 6, 30, tzinfo=UTC), 2),
        ),
        (
            datetime(2024, 11, 2, 1, 30, tzinfo=ZoneInfo("America/New_York")),
            "daily",
            datetime(2024, 11, 2, 5, 30, tzinfo=UTC),
            None,
            Occurrence(datetime(2024, 11, 3, 5, 30, tzinfo=UTC), 1),
        ),
        (
            datetime(2024, 11, 2, 1, 30, tzinfo=ZoneInfo("America/New_York")),
            "daily",
            datetime(2024, 11, 3, 5, 30, tzinfo=UTC),
            None,
            Occurrence(datetime(2024, 11, 4, 6, 30, tzinfo=UTC), 2),
        ),
        (
            datetime(2026, 11, 27, 9, tzinfo=UTC),
            "weekdays",
            datetime(2026, 11, 27, 9, tzinfo=UTC),
            None,
            Occurrence(datetime(2026, 11, 30, 9, tzinfo=UTC), 1),
        ),
        (
            datetime(2020, 1, 1, 9, tzinfo=UTC),
            "weekly",
            datetime(2030, 1, 1, tzinfo=UTC),
            None,
            Occurrence(datetime(2030, 1, 2, 9, tzinfo=UTC), 522),
        ),
        (
            datetime(2026, 11, 27, 9, tzinfo=UTC),
            "daily",
            datetime(2026, 11, 27, 9, tzinfo=UTC),
            date(2026, 11, 28),
            Occurrence(datetime(2026, 11, 28, 9, tzinfo=UTC), 1),
        ),
        (
            datetime(2026, 11, 27, 9, tzinfo=UTC),
            "daily",
            datetime(2027, 1, 1, tzinfo=UTC),
            date(2026, 11, 28),
            None,
        ),
    ],
)
def test_recurrence_keeps_wall_time_without_replaying_missed_dates(
    first, frequency, after, until, expected
):
    rule = RecurrenceRule(
        frequency=frequency,
        timezone=first.tzinfo.key if hasattr(first.tzinfo, "key") else "UTC",
        until=until,
    )
    assert next_occurrence(first, rule, after) == expected
