"""Bounded wall-clock recurrence; no polling, persistence or notification authority."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator

from aris.core.access.schemas import AccessContract

Frequency = Literal["daily", "weekdays", "weekly"]


class RecurrenceRule(AccessContract):
    frequency: Frequency
    timezone: str = Field(min_length=1, max_length=128)
    until: date | None = None

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Choose a valid IANA timezone") from None
        return value


@dataclass(frozen=True)
class Occurrence:
    due_at: datetime
    ordinal: int


def _local_instant(day: date, wall: time, zone: ZoneInfo) -> datetime | None:
    local = datetime.combine(day, wall.replace(tzinfo=None))
    candidates = []
    for fold in (0, 1):
        instant = local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == local:
            candidates.append(instant)
    return min(candidates, default=None)


def _ordinal(first: date, day: date, frequency: Frequency) -> int:
    days = (day - first).days
    if frequency == "daily":
        return days
    if frequency == "weekly":
        return days // 7
    weeks, remainder = divmod(days, 7)
    return weeks * 5 + sum((first.weekday() + offset) % 7 < 5 for offset in range(remainder))


def next_occurrence(first: datetime, rule: RecurrenceRule, after: datetime) -> Occurrence | None:
    """Return the first calendar instance strictly after `after`, in at most 15 dates."""
    if first.utcoffset() is None or after.utcoffset() is None:
        raise ValueError("Calendar instants require timezone")
    rule = RecurrenceRule.model_validate(rule.model_dump(mode="json"))
    zone = ZoneInfo(rule.timezone)
    anchor = first.astimezone(zone)
    if rule.frequency == "weekdays" and anchor.weekday() > 4:
        raise ValueError("First reminder must be a weekday")
    if rule.until is not None and rule.until < anchor.date():
        raise ValueError("End date precedes first reminder")
    if _local_instant(anchor.date(), anchor.timetz(), zone) != first.astimezone(UTC):
        raise ValueError("Choose the first instance of an ambiguous local time")
    start = max(anchor.date(), after.astimezone(zone).date())
    for offset in range(15):
        try:
            day = start + timedelta(days=offset)
        except OverflowError:
            return None
        if rule.until is not None and day > rule.until:
            return None
        days = (day - anchor.date()).days
        if rule.frequency == "weekdays" and day.weekday() > 4:
            continue
        if rule.frequency == "weekly" and days % 7:
            continue
        instant = _local_instant(day, anchor.timetz(), zone)
        if instant is not None and instant >= first.astimezone(UTC) and instant > after:
            return Occurrence(instant, _ordinal(anchor.date(), day, rule.frequency))
    raise ValueError("No valid occurrence within the bounded local calendar window")


def final_ordinal(first: datetime, rule: RecurrenceRule) -> int | None:
    """Last logical slot, including skipped wall times, for a finite definition."""
    if rule.until is None:
        return None
    anchor = first.astimezone(ZoneInfo(rule.timezone)).date()
    last = rule.until
    if rule.frequency == "weekdays" and last.weekday() > 4:
        last -= timedelta(days=last.weekday() - 4)
    return _ordinal(anchor, last, rule.frequency)
