"""Stable bounded day identities, using the configured calendar rather than fixed 24h."""

from datetime import UTC, date, datetime, time, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from aris.modules.lyra.window_schemas import UsageWindowQuery


def coverage_day_query(node_id: str, day: date, timezone: str) -> UsageWindowQuery:
    zone = ZoneInfo(timezone)
    return UsageWindowQuery(
        node_id=node_id,
        start_at=datetime.combine(day, time.min, zone).astimezone(UTC),
        end_at=datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC),
        timezone=timezone,
    )


def coverage_day_id(configuration_fingerprint: str, query: UsageWindowQuery) -> UUID:
    return uuid5(
        NAMESPACE_URL,
        "aris.lyra.current-day-coverage/"
        + configuration_fingerprint
        + "/"
        + query.node_id
        + "/"
        + query.timezone
        + "/"
        + query.start_at.isoformat(),
    )
