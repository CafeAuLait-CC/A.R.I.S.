"""Declared query conditions inspect task outcomes, never business facts or permissions."""

from collections.abc import Iterable
from typing import Literal

DependencyMode = Literal["all_available", "any_unavailable"]
_RECOVERABLE = frozenset({"not_enabled", "unavailable", "input_unavailable"})
FALLBACK_QUERY_TOOLS = frozenset(
    {
        "vega.hardware.general",
        "lyra.usage.mine",
        "lyra.reports.daily.mine",
        "lyra.reports.monthly.mine",
        "lyra.reports.weekly.mine",
        "nova.reservations.mine",
        "nova.reservations.choices",
        "nova.reservations.availability",
        "nova.quota.mine",
        "nova.reminders.mine",
    }
)


def dependency_matches(mode: DependencyMode, states: Iterable[str]) -> bool:
    values = tuple(states)
    if mode == "all_available":
        return all(value == "available" for value in values)
    return (
        mode == "any_unavailable"
        and bool(values)
        and all(value == "available" or value in _RECOVERABLE for value in values)
        and any(value in _RECOVERABLE for value in values)
    )
