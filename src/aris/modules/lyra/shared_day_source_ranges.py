"""Locate unopened original shared cells using bounded archive metadata reads."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import calendar_boundaries
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.day_provenance import DaySnapshotProvenance, SharedCellInventory
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.shared_day_evidence import MAX_SOURCE_REPORTS, SharedDayEvidenceRequest
from aris.modules.lyra.shared_day_revision import MAX_DAY_EVIDENCE
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay
from aris.modules.lyra.window_schemas import WindowCoverageCell
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow
from aris.modules.vega.usage_archive_service import VegaUsageArchive

MAX_COMPONENTS = 32


@dataclass(frozen=True)
class SharedDaySourceRange:
    request: SharedDayEvidenceRequest
    start_at: datetime
    end_at: datetime
    cell_count: int


def _flank(
    times: tuple[tuple[int, datetime], ...], edge: datetime, *, left: bool
) -> tuple[int, datetime]:
    clocks = [instant for _, instant in times]
    if clocks != sorted(clocks):
        raise DomainError("CONFLICT", "Archived compute sample order changed", 409)
    candidates = [stamp for stamp in clocks if (stamp < edge if left else stamp > edge)]
    if edge not in clocks or not candidates:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "A shared cell has no verifiable adjacent compute sample", 503
        )
    adjacent = max(candidates) if left else min(candidates)
    return next((seq, stamp) for seq, stamp in times if stamp == adjacent)


def locate_day_source_ranges(
    db: Session,
    archive: VegaUsageArchive,
    reference: WeeklySourceDay,
    configuration: ProcessingCoverageConfiguration,
    timezone: str,
    now: datetime,
) -> tuple[SharedDaySourceRange, ...]:
    """Caller has verified the published week and authorized its exact node."""
    saved = UsageWindowRepository(db).retained(reference.snapshot_id)
    if saved is None:
        raise DomainError("NOT_FOUND", "The original reporting day is unavailable", 404)
    window = saved.window if isinstance(saved, StoredUsageWindow) else saved
    original_fp = (
        saved.fingerprint if isinstance(saved, StoredUsageWindow) else saved.snapshot_fingerprint
    )
    bounds = calendar_boundaries(reference.day, reference.day, timezone)
    if (
        original_fp != reference.snapshot_fingerprint
        or window.configuration != configuration
        or window.query.timezone != timezone
        or window.query.owner_id is not None
        or (window.query.start_at, window.query.end_at) != bounds
        or saved.created_at > now
        or window.source.read_at < bounds[-1]
    ):
        raise DomainError("CONFLICT", "The original reporting day binding changed", 409)
    keys = set(
        RetentionRepository(db)
        .sealed_cell_keys((reference.snapshot_id,))
        .get(reference.snapshot_id, ())
    )
    if (
        configuration.trace.continuity.owner_accounting != "exclusive"
        or not window.unknown_gpu_microseconds
    ):
        if keys:
            raise DomainError("CONFLICT", "Sealed sources differ from the original day", 409)
        return ()
    if not isinstance(saved, StoredUsageWindow):
        if isinstance(
            saved, DaySnapshotProvenance
        ) and saved.shared_inventory == SharedCellInventory.of(keys):
            return ()
        raise DomainError(
            "USAGE_DETAIL_EXPIRED", "Original shared interval details are unavailable", 410
        )

    cells = sorted(
        (c for c in saved.window.cells if c.state == "unknown" and c.reason == "MULTIPLE_OWNERS"),
        key=lambda c: (c.start_at, c.end_at, c.gpu_uuid),
    )
    if not keys.issubset({(c.gpu_uuid, c.start_at) for c in cells}):
        raise DomainError("CONFLICT", "A sealed interval differs from the original day", 409)
    existing = (
        SharedDaySealRepository(db).references_for_days(
            configuration.trace.node_id, {reference.snapshot_id: reference.snapshot_fingerprint}
        )
        if keys
        else ()
    )
    groups: list[tuple[datetime, datetime, int]] = []
    covered: list[WindowCoverageCell] = []
    for cell in cells:
        if (cell.gpu_uuid, cell.start_at) in keys:
            covered.append(cell)
        elif groups and cell.start_at <= groups[-1][1]:
            start, end, count = groups[-1]
            groups[-1] = (start, max(end, cell.end_at), count + 1)
        else:
            groups.append((cell.start_at, cell.end_at, 1))
    if len(groups) > MAX_COMPONENTS:
        raise DomainError(
            "SHARED_SOURCE_LIMIT", "Too many separate original intervals to locate in one day", 422
        )

    source = window.source
    result: list[SharedDaySourceRange] = []

    def nearby(instant: datetime) -> tuple[tuple[int, datetime], ...]:
        return archive.nearby_compute_times_in_transaction(
            db, source.query, instant, source.highest_committed_seq
        )

    for start, end, count in groups:
        first, left = _flank(nearby(start), start, left=True)
        last, right = _flank(nearby(end), end, left=False)
        if last < first:
            raise DomainError("CONFLICT", "The original shared archive sequence order changed", 409)
        if last - first + 1 > MAX_SOURCE_REPORTS:
            raise DomainError(
                "SHARED_SOURCE_LIMIT",
                "An indivisible shared interval exceeds 512 archived packets",
                422,
            )
        if any(cell.start_at < right and cell.end_at > left for cell in covered):
            raise DomainError(
                "CONFLICT", "A shared source overlaps an already sealed interval", 409
            )
        if (
            result
            and last - result[-1].request.first_seq < MAX_SOURCE_REPORTS
            and not any(result[-1].end_at < c.end_at and c.start_at < start for c in covered)
        ):
            prev = result.pop()
            if first < prev.request.first_seq or last <= prev.request.last_seq:
                raise DomainError(
                    "CONFLICT", "The original shared archive ranges are inconsistent", 409
                )
            start, first, count = prev.start_at, prev.request.first_seq, count + prev.cell_count
        request = SharedDayEvidenceRequest(
            node_id=configuration.trace.node_id,
            snapshot_id=reference.snapshot_id,
            expected_snapshot_fingerprint=reference.snapshot_fingerprint,
            first_seq=first,
            last_seq=last,
        )
        result.append(SharedDaySourceRange(request, start, end, count))
    if len(result) + len(existing) > MAX_DAY_EVIDENCE:
        raise DomainError(
            "SHARED_SOURCE_LIMIT", "Too many distinct shared source ranges for this day", 422
        )
    for item in result:
        req = item.request
        rows = archive.context_samples_in_transaction(db, source.query, req.first_seq, req.last_seq)
        if len(rows) != req.last_seq - req.first_seq + 1:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Original shared packet range is incomplete", 503
            )
        if any(r.received_at > source.read_at for r in rows):
            raise DomainError("CONFLICT", "A shared packet arrived after the original capture", 409)
    return tuple(result)
