from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def utc(value: datetime) -> datetime:
    """Restore SQLite's missing zone; preserve PostgreSQL's UTC instant."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def calendar_boundaries(start: date, end: date, timezone: str) -> tuple[datetime, ...]:
    """UTC instants for local midnights, including DST and skipped local dates."""
    zone = ZoneInfo(timezone)
    return tuple(
        datetime.combine(start + timedelta(days=index), time.min, zone).astimezone(UTC)
        for index in range((end - start).days + 2)
    )


def natural_week_start_utc(value: str, timezone: str, complete_weeks: int) -> str:
    """SQLite calendar arithmetic equivalent to PostgreSQL AT TIME ZONE.

    This is a pure calendar conversion, independent of application domains and
    database contents. The caller supplies the timestamp (including SQL now).
    """
    from datetime import UTC, datetime, time, timedelta
    from zoneinfo import ZoneInfo

    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.utcoffset() is None:
        instant = instant.replace(tzinfo=UTC)
    if type(complete_weeks) is not int or not 0 <= complete_weeks <= 52:
        raise ValueError("Complete natural weeks must be between zero and fifty-two")
    zone = ZoneInfo(timezone)
    day = instant.astimezone(zone).date()
    boundary = day - timedelta(days=day.weekday() + 7 * complete_weeks)
    return datetime.combine(boundary, time.min, zone).astimezone(UTC).isoformat()
