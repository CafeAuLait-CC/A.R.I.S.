"""Owner dialogue boundaries do not change per-turn execution or spending budgets."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_usage import ModelUsageTotals


class DialogueLimits(ModelContract):
    max_turns: int = Field(default=2000, ge=1, le=2000, strict=True)
    max_tokens: int = Field(
        default=0, ge=0, le=1_000_000_000_000, strict=True, exclude_if=lambda value: value == 0
    )
    max_cost_usd: Decimal = Field(
        default=Decimal(0),
        ge=0,
        le=1_000_000,
        max_digits=13,
        decimal_places=6,
        exclude_if=lambda value: value == 0,
    )
    accept_until: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("accept_until")
    @classmethod
    def utc_deadline(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class DialogueEnding(ModelContract):
    reason: Literal[
        "owner_ended",
        "turn_limit",
        "expired",
        "token_limit",
        "usage_unverified",
        "cost_limit",
        "cost_unverified",
    ]
    at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def exact_time(self) -> "DialogueEnding":
        if (self.reason in {"owner_ended", "expired"}) != (self.at is not None):
            raise ValueError("Only an observed or configured deadline has an exact end time")
        return self


class CloseModelConversation(ModelContract):
    conversation_id: UUID
    expected_version: int = Field(ge=1, le=2000, strict=True)


def saved_limits(value: str | None) -> DialogueLimits | None:
    if value is None:
        return None
    try:
        if len(value.encode()) > 512:
            raise ValueError("Dialogue limits are too large")
        result = DialogueLimits.model_validate_json(value)
        if result.model_dump_json() != value:
            raise ValueError("Dialogue limits differ from their canonical definition")
        return result
    except (ValueError, TypeError, RecursionError):
        raise DomainError(
            "MODEL_CONVERSATION_UNAVAILABLE", "Dialogue limits are unavailable", 503
        ) from None


def ending(
    limits: DialogueLimits | None,
    version: int,
    closed_at: datetime | None,
    closed_reason: str | None,
    now: datetime,
) -> DialogueEnding | None:
    if (closed_at is None) != (closed_reason is None) or closed_reason not in (
        None,
        "owner_ended",
    ):
        raise DomainError("MODEL_CONVERSATION_UNAVAILABLE", "Dialogue ending is unavailable", 503)
    if closed_at is not None:
        return DialogueEnding(reason="owner_ended", at=utc(closed_at))
    if version >= (limits.max_turns if limits is not None else 2000):
        return DialogueEnding(reason="turn_limit")
    if limits is not None and limits.accept_until is not None and now >= limits.accept_until:
        return DialogueEnding(reason="expired", at=limits.accept_until)
    return None


def usage_ending(
    limits: DialogueLimits, totals: ModelUsageTotals, in_progress: int
) -> DialogueEnding | None:
    if not limits.max_tokens and not limits.max_cost_usd:
        return None
    if (
        limits.max_tokens
        and totals.known_input_tokens + totals.known_output_tokens >= limits.max_tokens
    ):
        return DialogueEnding(reason="token_limit")
    if limits.max_cost_usd and totals.known_cost_usd >= limits.max_cost_usd:
        return DialogueEnding(reason="cost_limit")
    if limits.max_tokens and (
        totals.missing_input_reports > in_progress or totals.missing_output_reports > in_progress
    ):
        return DialogueEnding(reason="usage_unverified")
    if limits.max_cost_usd and totals.missing_cost_reports > in_progress:
        return DialogueEnding(reason="cost_unverified")
    return None
