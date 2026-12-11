"""Keep an outgoing week's last eligible compute sample for the following original day."""

from datetime import datetime
from uuid import UUID

from sqlalchemy.orm import Session

from aris.modules.lyra.retained_day_source import (
    retained_day_sources_in_transaction,
    unsealed_shared_days_in_transaction,
)
from aris.modules.lyra.shared_day_evidence import MAX_SOURCE_REPORTS
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.vega.storage_schemas import RetentionPrefixPreview
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ, UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive


def protect_next_shared_context(
    db: Session,
    archive: VegaUsageArchive,
    source: UsageArchiveHeadQuery,
    prefix: RetentionPrefixPreview,
    end: datetime,
    following: tuple[CoverageScheduleDefinition, DailyCoveragePeriodResult] | None,
) -> RetentionPrefixPreview:
    first, through = prefix.first_seq, prefix.through_seq
    if first is None or through is None:
        return prefix
    # An unpublished successor may start a shared interval at its opening instant.
    bounds: list[tuple[datetime, datetime | None, int]] = [(end, None, MAX_ARCHIVE_SEQ)]
    if following is not None:
        definition, period = following
        targets = {day.day: day.query for day in daily_coverage_targets(definition, period.week)}
        refs = {
            day.snapshot_id: (targets[day.day], day.snapshot_fingerprint)
            for day in period.report.days
        }
        days = retained_day_sources_in_transaction(
            db, source.node_id, refs, include_session_context=definition.session_occupancy is True
        )
        if len(days) == 7 and not any(day.retired_unknown for day in days.values()):
            unsealed: frozenset[UUID] = unsealed_shared_days_in_transaction(db, days.values())
            bounds = [
                (day.earliest_shared_start, day.freeze.read_at, day.freeze.through_seq)
                for id, day in days.items()
                if id in unsealed and day.earliest_shared_start is not None
            ]
    if not bounds:
        return prefix
    # A review range is at most 512 consecutive sequences, including its left
    # flank. Inspect only metadata for the proposed prefix and that finite lookahead.
    horizon = min(MAX_ARCHIVE_SEQ, through + MAX_SOURCE_REPORTS - 1)
    rows = archive.context_samples_in_transaction(db, source, first, horizon)
    anchor = through + 1
    for start, freeze, ceiling in bounds:
        outgoing = [
            row.seq
            for row in rows
            if row.seq <= min(through, ceiling)
            and row.telemetry
            and (freeze is None or row.received_at <= freeze)
        ]
        if not outgoing:
            continue
        last = outgoing[-1]
        lookahead = min(ceiling, last + MAX_SOURCE_REPORTS - 1)
        later = [
            row
            for row in rows
            if through < row.seq <= lookahead
            and row.telemetry
            and (freeze is None or row.received_at <= freeze)
        ]
        # Another retained observation before the earliest shared interval can
        # stand as its left flank. A later receipt may fall outside a future freeze.
        if (
            later
            and later[0].compute_at is not None
            and later[0].compute_at < start
            and (freeze is not None or later[0].received_at <= end)
        ):
            continue
        if (rows and rows[-1].seq >= lookahead) and not any(
            row.compute_at is None or row.compute_at >= start for row in later
        ):
            continue
        anchor = min(anchor, last)
    if anchor > through:
        return prefix
    return RetentionPrefixPreview(
        first_seq=first if first < anchor else None,
        through_seq=anchor - 1 if first < anchor else None,
        stop_reason="protected_sequence",
        stopped_before_seq=anchor,
    )
