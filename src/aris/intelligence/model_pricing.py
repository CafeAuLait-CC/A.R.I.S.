"""Explicit flat token rates are estimates, never a provider billing guarantee."""

from decimal import ROUND_HALF_EVEN, Decimal

from pydantic import Field

from aris.intelligence.model_schemas import ModelContract, ModelUsage


class ModelPricing(ModelContract):
    input_usd_per_million: Decimal = Field(ge=0, le=10**6, max_digits=13, decimal_places=6)
    output_usd_per_million: Decimal = Field(ge=0, le=10**6, max_digits=13, decimal_places=6)

    def estimate(self, usage: ModelUsage) -> Decimal | None:
        if usage.input_tokens is None or usage.output_tokens is None:
            return None
        amount = (
            usage.input_tokens * self.input_usd_per_million
            + usage.output_tokens * self.output_usd_per_million
        ) / Decimal(10**6)
        return amount.quantize(Decimal("0.000000001"), rounding=ROUND_HALF_EVEN)


def saved_pricing(value: str | None) -> ModelPricing | None:
    return ModelPricing.model_validate_json(value) if value is not None else None
