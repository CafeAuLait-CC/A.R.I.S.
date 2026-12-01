"""Optional daily admission thresholds; provider billing remains an independent authority."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, field_validator

from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_usage import ModelUsageTotals


class WorkspaceDailyBudget(ModelContract):
    timezone: str = Field(default="America/Vancouver", min_length=1, max_length=64)
    daily_limit_tokens: int = Field(default=0, ge=0, le=1_000_000_000_000, strict=True)
    daily_limit_usd: Decimal = Field(
        default=Decimal(0), ge=0, le=1_000_000, max_digits=13, decimal_places=6
    )

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Choose an IANA timezone") from None
        return value

    @property
    def unlimited(self) -> bool:
        return self.daily_limit_tokens == 0 and self.daily_limit_usd == 0


class SaveWorkspaceDailyBudget(ModelContract):
    expected_version: int = Field(ge=0, le=2_147_483_646, strict=True)
    settings: WorkspaceDailyBudget


type BudgetState = Literal[
    "unlimited", "available", "token_limit", "cost_limit", "usage_unverified", "cost_unverified"
]


class WorkspaceDailyBudgetView(ModelContract):
    version: int = Field(ge=0)
    settings: WorkspaceDailyBudget
    state: BudgetState
    can_start: bool
    can_manage: bool
    start_at: AwareDatetime
    end_at: AwareDatetime
    read_at: AwareDatetime
    updated_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)
    totals: ModelUsageTotals | None = Field(default=None, exclude_if=lambda value: value is None)
    in_progress: int | None = Field(default=None, exclude_if=lambda value: value is None, ge=0)


def daily_budget_period(now: datetime, timezone: str) -> tuple[datetime, datetime]:
    if now.utcoffset() is None:
        raise ValueError("Daily budget clock must be aware")
    zone = ZoneInfo(timezone)
    day = now.astimezone(zone).date()
    return (
        datetime.combine(day, time(), zone).astimezone(UTC),
        datetime.combine(day + timedelta(days=1), time(), zone).astimezone(UTC),
    )


def daily_budget_state(
    settings: WorkspaceDailyBudget, totals: ModelUsageTotals, in_progress: int
) -> BudgetState:
    if settings.unlimited:
        return "unlimited"
    if settings.daily_limit_tokens and (
        totals.known_input_tokens + totals.known_output_tokens >= settings.daily_limit_tokens
    ):
        return "token_limit"
    if settings.daily_limit_usd and totals.known_cost_usd >= settings.daily_limit_usd:
        return "cost_limit"
    if settings.daily_limit_tokens and (
        totals.missing_input_reports > in_progress or totals.missing_output_reports > in_progress
    ):
        return "usage_unverified"
    if settings.daily_limit_usd and totals.missing_cost_reports > in_progress:
        return "cost_unverified"
    return "available"
