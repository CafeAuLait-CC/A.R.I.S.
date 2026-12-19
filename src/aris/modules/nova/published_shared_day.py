"""Verified transfers from unassigned GPU time to historical shared residents."""

from collections import defaultdict
from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_rollup import CoverageDuration
from aris.modules.lyra.saved_daily_summary import DailyOwnerUsage, SavedDailySummary
from aris.modules.lyra.shared_day_revision import Digest, DurationKey
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay


def _key(row: CoverageDuration) -> DurationKey:
    return (row.gpu_uuid, row.state, row.owner_id, row.shared_owner_ids)


class PublishedSharedDay(AccessContract):
    source: WeeklySourceDay
    candidate_fingerprint: Digest
    revision_fingerprint: Digest
    coverage: Literal["complete", "partial", "unknown"]
    transfers: tuple[CoverageDuration, ...] = Field(max_length=16384)

    @model_validator(mode="after")
    def credits(self) -> "PublishedSharedDay":
        if any(not row.credited_owner_ids for row in self.transfers) or len(
            {_key(row) for row in self.transfers}
        ) != len(self.transfers):
            raise ValueError("A shared-day transfer credits one distinct set of residents")
        return self

    def verified_credits(self, owner: UUID | None) -> tuple[CoverageDuration, ...]:
        return tuple(
            row
            for row in self.transfers
            if (row.state == "recorded" if owner is None else owner in row.credited_owner_ids)
        )

    def verified_delta(self, owner: UUID | None) -> int:
        return sum(row.microseconds for row in self.verified_credits(owner))

    def corrected_summary(self, base: SavedDailySummary) -> SavedDailySummary:
        if (base.snapshot_id, base.snapshot_fingerprint, base.source_summary_fingerprint) != (
            self.source.snapshot_id,
            self.source.snapshot_fingerprint,
            self.source.rollup_fingerprint,
        ):
            raise DomainError("CONFLICT", "Shared usage belongs to another saved day", 409)
        owner = base.query.owner_id
        if owner is None:
            credits = tuple(row for row in self.transfers if row.state == "recorded")
        else:
            credits = tuple(
                credit for row in self.transfers if (credit := row.for_owner(owner)) is not None
            )
        durations = apply_shared_transfers((*base.durations, *credits), ())
        verified = sum(row.microseconds for row in durations)
        gaps = base.verified_retained_gap_microseconds
        owners = base.owner_usage
        if owners is not None:
            amounts = {r.owner_id: r.recorded_microseconds for r in owners}
            retained = {r.owner_id: r.retained_gap_microseconds for r in owners}
            for row in self.transfers:
                for id in row.credited_owner_ids:
                    amounts[id] = amounts.get(id, 0) + row.microseconds
            if len(amounts) > 128:
                raise DomainError("USAGE_REPORT_TOO_LARGE", "Saved day has too many owners", 503)
            owners = tuple(
                DailyOwnerUsage(
                    owner_id=id,
                    recorded_microseconds=amounts[id],
                    retained_gap_microseconds=retained.get(id, 0) if gaps is not None else None,
                    session_microseconds=amounts[id] + (retained.get(id) or 0)
                    if gaps is not None
                    else None,
                )
                for id in sorted(amounts, key=str)
            )
        updated = base.model_copy(
            update={
                "owner_usage": owners,
                "coverage": self.coverage,
                "durations": durations,
                "verified_usage_microseconds": verified,
                "total_usage_microseconds": verified if self.coverage == "complete" else None,
                "verified_session_microseconds": verified + gaps if gaps is not None else None,
            }
        )
        return SavedDailySummary.model_validate(
            {**updated.model_dump(mode="json"), "fingerprint": updated.content_fingerprint()}
        )


def shared_transfers(
    before: tuple[CoverageDuration, ...], after: tuple[CoverageDuration, ...]
) -> tuple[CoverageDuration, ...]:
    original = {_key(row): row.microseconds for row in before}
    credits = tuple(
        row.model_copy(update={"microseconds": delta})
        for row in after
        if row.credited_owner_ids and (delta := row.microseconds - original.get(_key(row), 0)) > 0
    )
    reconstructed = apply_shared_transfers(before, credits)
    if {_key(row): row.microseconds for row in reconstructed} != {
        _key(row): row.microseconds for row in after
    }:
        raise ValueError("Shared-day attribution changed time outside unassigned GPU intervals")
    return credits


def apply_shared_transfers(
    before: tuple[CoverageDuration, ...], transfers: Iterable[CoverageDuration]
) -> tuple[CoverageDuration, ...]:
    totals: dict[DurationKey, int] = defaultdict(int)
    for row in before:
        totals[_key(row)] += row.microseconds
    for row in transfers:
        unknown: DurationKey = (row.gpu_uuid, "unknown", None, ())
        totals[unknown] -= row.microseconds
        if totals[unknown] < 0:
            raise ValueError("Shared-day attribution exceeds unassigned physical GPU time")
        totals[_key(row)] += row.microseconds
    return tuple(
        CoverageDuration(
            gpu_uuid=gpu, state=state, owner_id=owner, shared_owner_ids=members, microseconds=amount
        )
        for (gpu, state, owner, members), amount in sorted(
            totals.items(), key=lambda pair: (pair[0][0], pair[0][1], str(pair[0][2]), pair[0][3])
        )
        if amount
    )
