"""Per-owner interval peaks across nodes, serialized for normal Nova writes."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.contracts import DomainError
from aris.modules.nova.availability_schemas import AvailabilityContract, AvailabilityQuery

if TYPE_CHECKING:
    from aris.modules.nova.repo import ReservationRepository


class OwnerConcurrencyEvidence(AvailabilityContract):
    owner_id: UUID
    query: AvailabilityQuery
    maximum: int = Field(ge=1, le=128, strict=True)
    existing_peak: int = Field(ge=0, strict=True)
    requested_peak: int = Field(ge=1, strict=True)
    source_intervals: int = Field(ge=0, le=4096, strict=True)
    sources_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    assessed_at: AwareDatetime

    @model_validator(mode="after")
    def allowed_peak(self) -> OwnerConcurrencyEvidence:
        if (
            not self.existing_peak
            <= self.requested_peak
            <= min(self.maximum, self.existing_peak + 1)
        ):
            raise ValueError("Owner concurrency evidence exceeds its configured limit")
        return self


def _peak(intervals: tuple[tuple[str, datetime, datetime], ...]) -> int:
    # Merge per GPU before sweeping, so the metric is distinct GPUs, and process
    # ends before starts at the same instant to preserve half-open boundaries.
    grouped: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for gpu, start, end in intervals:
        grouped[gpu].append((start, end))
    events: list[tuple[datetime, int]] = []
    for ranges in grouped.values():
        merged: list[tuple[datetime, datetime]] = []
        for start, end in sorted(ranges):
            if merged and merged[-1][1] >= start:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        for start, end in merged:
            events.extend(((start, 1), (end, -1)))
    current = peak = 0
    for _, change in sorted(events):
        current += change
        peak = max(peak, current)
    return peak


def require_owner_concurrency(
    repo: ReservationRepository,
    owner_id: UUID,
    query: AvailabilityQuery,
    maximum: int | None,
    at: datetime,
    *,
    exclude_id: str | None = None,
) -> OwnerConcurrencyEvidence | None:
    if maximum is None:
        return None
    repo.lock_owner(str(owner_id))
    sources = repo.owner_intervals(str(owner_id), query, exclude_id=exclude_id)
    intervals = tuple(
        (gpu, max(start, query.start_at), min(end, query.end_at)) for gpu, start, end in sources
    )
    requested = _peak((*intervals, (query.gpu_uuid, query.start_at, query.end_at)))
    if requested > maximum:
        raise DomainError(
            "CONCURRENT_GPU_LIMIT_REACHED", "Overlapping GPU reservations exceed your limit", 409
        )
    body = [(gpu, start.isoformat(), end.isoformat()) for gpu, start, end in sources]
    return OwnerConcurrencyEvidence(
        owner_id=owner_id,
        query=query,
        maximum=maximum,
        existing_peak=_peak(intervals),
        requested_peak=requested,
        source_intervals=len(sources),
        sources_fingerprint=hashlib.sha256(
            b"aris.nova.owner_intervals\x00" + json.dumps(body, separators=(",", ":")).encode()
        ).hexdigest(),
        assessed_at=at,
    )
