"""Resolve reviewed data transformations without executable expressions or external IO."""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import JsonValue

from aris.core.contracts import DomainError
from aris.modules.reminders.recurrence import RecurrenceRule
from aris.modules.reminders.schemas import MAX_REMINDER_DAYS
from aris.plugins.manifest import (
    AfterMinutesArgument,
    Argument,
    BeforeDeadlineArgument,
    ConstantArgument,
    LocalTimeArgument,
    RepeatRuleArgument,
    TaskResultArgument,
    TextTemplateArgument,
)


def _local_instant(local: datetime, zone: ZoneInfo) -> datetime:
    candidates = {
        instant
        for fold in (0, 1)
        if (instant := local.replace(tzinfo=zone, fold=fold).astimezone(UTC))
        .astimezone(zone)
        .replace(tzinfo=None)
        == local
    }
    if len(candidates) != 1:
        raise ValueError("The specified local time is absent or ambiguous")
    return candidates.pop()


def _deadline(argument: BeforeDeadlineArgument, values: dict[str, str], now: datetime) -> str:
    try:
        raw = values[argument.deadline]
        days = (
            values[argument.days_before]
            if isinstance(argument.days_before, str)
            else str(argument.days_before)
        )
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?", raw):
            raise ValueError("A local deadline must include its date and time")
        if not re.fullmatch(r"0|[1-9][0-9]?", days) or int(days) > 30:
            raise ValueError("Choose zero to thirty calendar days before the deadline")
        local = datetime.fromisoformat(raw)
        zone = ZoneInfo(values[argument.timezone])
        deadline = _local_instant(local, zone)
        reminder = _local_instant(local - timedelta(days=int(days)), zone)
        if (
            not now + timedelta(minutes=2)
            <= reminder
            <= deadline
            <= now + timedelta(days=MAX_REMINDER_DAYS)
        ):
            raise ValueError("Choose a future deadline and reminder within the supported year")
        return reminder.isoformat()
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        raise DomainError(
            "PLUGIN_TIME_INVALID",
            "Check the future deadline, IANA timezone and lead days; "
            "ambiguous local times need another time",
            422,
        ) from None


def resolve_argument(
    argument: Argument,
    values: dict[str, str],
    display: dict[str, str],
    prepared_at: datetime,
    *,
    reminder_time: bool = False,
) -> JsonValue:
    if isinstance(argument, TaskResultArgument):
        raise ValueError("Task results require the owning read plan's dependency context")
    if isinstance(argument, ConstantArgument):
        return argument.value
    if isinstance(argument, TextTemplateArgument):
        result = argument.template.format_map(display)
        if len(result) > 1000:
            raise DomainError("PLUGIN_INPUT_INVALID", "Reminder text exceeds its length limit", 422)
        return result
    if isinstance(argument, RepeatRuleArgument):
        try:
            return RecurrenceRule.model_validate(
                {"frequency": values[argument.frequency], "timezone": values[argument.timezone]}
            ).model_dump(mode="json")
        except ValueError:
            raise DomainError(
                "PLUGIN_INPUT_INVALID", "Check the repeating frequency and IANA timezone", 422
            ) from None
    if isinstance(argument, LocalTimeArgument):
        try:
            raw = values[argument.name]
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?", raw):
                raise ValueError("Choose a complete local booking date and time")
            return _local_instant(
                datetime.fromisoformat(raw), ZoneInfo(values[argument.timezone])
            ).isoformat()
        except (ValueError, OverflowError, ZoneInfoNotFoundError):
            raise DomainError(
                "PLUGIN_TIME_INVALID" if reminder_time else "PLUGIN_BOOKING_TIME_INVALID",
                "Check the reminder date and IANA timezone; choose an unambiguous local time"
                if reminder_time
                else "Check the booking date and IANA timezone; choose an unambiguous local time",
                422,
            ) from None
    if isinstance(argument, AfterMinutesArgument | BeforeDeadlineArgument):
        if prepared_at.utcoffset() is None:
            raise ValueError("Workflow reminder times require an aware host clock")
        if isinstance(argument, BeforeDeadlineArgument):
            return _deadline(argument, values, prepared_at.astimezone(UTC))
        value = values[argument.name]
        if not re.fullmatch(r"[1-9][0-9]{0,4}", value) or not 2 <= int(value) <= 10080:
            raise DomainError(
                "PLUGIN_INPUT_INVALID", "Choose a reminder delay of two minutes to seven days", 422
            )
        return (prepared_at.astimezone(UTC) + timedelta(minutes=int(value))).isoformat()
    return values[argument.name]
