"""Usage totals remain useful with no spending ceiling and with partial provider reports."""

from decimal import Decimal
from typing import Literal

from pydantic import Field

from aris.intelligence.model_schemas import ModelContract, ModelResult


class ModelBudget(ModelContract):
    daily_limit_usd: Decimal = Field(default=Decimal(0), ge=0, max_digits=13, decimal_places=6)
    daily_limit_tokens: int = Field(
        default=0, ge=0, le=1_000_000_000_000, strict=True, exclude_if=lambda value: value == 0
    )
    timezone: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def unlimited(self) -> bool:
        return self.daily_limit_usd == self.daily_limit_tokens == 0


class ModelUsageTotals(ModelContract):
    attempts: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    interrupted: int = Field(default=0, ge=0)
    known_input_tokens: int = Field(default=0, ge=0)
    known_output_tokens: int = Field(default=0, ge=0)
    missing_input_reports: int = Field(default=0, ge=0)
    missing_output_reports: int = Field(default=0, ge=0)
    known_cost_usd: Decimal = Field(default=Decimal(0), ge=0)
    missing_cost_reports: int = Field(default=0, ge=0)
    cost_basis: Literal["configured_estimate"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def full_cost_usd(self) -> Decimal | None:
        return None if self.missing_cost_reports else self.known_cost_usd

    def add(
        self, result: ModelResult | None, *, cost_usd: Decimal | None = None
    ) -> "ModelUsageTotals":
        if cost_usd is not None and (not cost_usd.is_finite() or cost_usd < 0):
            raise ValueError("Recorded model costs must be finite and nonnegative")
        usage = result.usage if result is not None else None
        success = result is not None and result.outcome in {"completed", "tool_calls"}
        interrupted = result is None or result.outcome == "interrupted"
        return ModelUsageTotals(
            attempts=self.attempts + 1,
            completed=self.completed + int(success),
            failed=self.failed + int(not success and not interrupted),
            interrupted=self.interrupted + int(interrupted),
            known_input_tokens=self.known_input_tokens
            + ((usage.input_tokens or 0) if usage else 0),
            known_output_tokens=self.known_output_tokens
            + ((usage.output_tokens or 0) if usage else 0),
            missing_input_reports=self.missing_input_reports
            + int(usage is None or usage.input_tokens is None),
            missing_output_reports=self.missing_output_reports
            + int(usage is None or usage.output_tokens is None),
            known_cost_usd=self.known_cost_usd + (cost_usd or Decimal(0)),
            missing_cost_reports=self.missing_cost_reports + int(cost_usd is None),
            cost_basis="configured_estimate" if cost_usd is not None else self.cost_basis,
        )


class ModelUsageGroup(ModelContract):
    protocol: str = Field(min_length=1, max_length=32)
    model: str = Field(min_length=1, max_length=256)
    totals: ModelUsageTotals
    in_progress: int = Field(ge=0)
