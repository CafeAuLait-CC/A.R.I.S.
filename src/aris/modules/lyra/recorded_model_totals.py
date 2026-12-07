"""Own verified model totals from ledger indexes; source completeness stays unknown."""

from collections import defaultdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.indexed_usage_history import _verified
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, canonical_ledger, ledger_fingerprint
from aris.modules.lyra.ledger_window_read import LedgerWindowRead
from aris.modules.lyra.recorded_usage import MICROSECOND
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.lyra.usage_intervals import IntervalContract


class RecordedModelAmount(IntervalContract):
    model: str = Field(min_length=1, max_length=256)
    timing_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    posting_configuration_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    recorded_microseconds: int = Field(gt=0, strict=True)
    start_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)
    end_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def observed_bounds(self) -> "RecordedModelAmount":
        if (self.start_at is None) != (self.end_at is None) or (
            self.start_at is not None and self.end_at is not None and self.start_at >= self.end_at
        ):
            raise ValueError("Recorded model bounds require a positive observed range")
        return self


class RecordedModelTotals(IntervalContract):
    assessment_scope: Literal["own_recorded_model_totals"] = "own_recorded_model_totals"
    source_coverage: Literal["unknown"] = "unknown"
    total_usage_microseconds: None = None
    quota_usage_available: Literal[False] = False
    owner_id: UUID
    query: UsageHistoryQuery
    ledger: UsageLedgerHead
    read_at: AwareDatetime
    selection_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    recorded_microseconds: int = Field(ge=0, strict=True)
    amounts: tuple[RecordedModelAmount, ...] = Field(max_length=256)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return ledger_fingerprint(
            "own_recorded_model_totals", canonical_ledger(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_totals(self) -> "RecordedModelTotals":
        keys = tuple(
            (item.model, item.timing_fingerprint, item.posting_configuration_fingerprint or "")
            for item in self.amounts
        )
        if (
            self.query.node_id != self.ledger.node_id
            or (self.ledger.revision == 0 and self.recorded_microseconds != 0)
            or (self.query.snapshot is not None and self.query.snapshot != self.ledger)
            or self.query.end_at > self.read_at
            or keys != tuple(sorted(set(keys)))
            or sum(item.recorded_microseconds for item in self.amounts)
            != self.recorded_microseconds
            or any(
                item.start_at is not None
                and item.end_at is not None
                and not self.query.start_at <= item.start_at < item.end_at <= self.query.end_at
                for item in self.amounts
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Recorded model totals differ from their fixed ledger selection")
        return self


def recorded_model_totals(query: UsageHistoryQuery, view: LedgerWindowRead) -> RecordedModelTotals:
    _verified(query, view)
    if view.query.owner_id is None:
        raise ValueError("Own model totals require one explicit owner")
    totals: dict[tuple[str, str, str | None], int] = defaultdict(int)
    bounds: dict[tuple[str, str, str | None], tuple[datetime, datetime]] = {}
    for entry in view.active:
        if entry.owner_id != view.query.owner_id:
            raise ValueError("Model total contains another owner's measurement")
        key = (entry.model, entry.timing_fingerprint, entry.posting_configuration_fingerprint)
        start, end = max(entry.start_at, query.start_at), min(entry.end_at, query.end_at)
        totals[key] += (end - start) // MICROSECOND
        old_start, old_end = bounds.get(key, (start, end))
        bounds[key] = min(start, old_start), max(end, old_end)
    if len(totals) > 256 or any(amount <= 0 for amount in totals.values()):
        raise ValueError("Model total selection exceeds its supported bounds")
    amounts = tuple(
        RecordedModelAmount(
            model=model,
            timing_fingerprint=timing,
            posting_configuration_fingerprint=posting,
            recorded_microseconds=amount,
            start_at=bounds[(model, timing, posting)][0],
            end_at=bounds[(model, timing, posting)][1],
        )
        for (model, timing, posting), amount in sorted(
            totals.items(), key=lambda item: (item[0][0], item[0][1], item[0][2] or "")
        )
    )
    draft = RecordedModelTotals.model_construct(
        owner_id=view.query.owner_id,
        query=query,
        ledger=view.head,
        read_at=view.read_at,
        selection_fingerprint=view.fingerprint,
        recorded_microseconds=sum(totals.values()),
        amounts=amounts,
        fingerprint="0" * 64,
    )
    return RecordedModelTotals.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
