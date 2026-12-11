"""Apply retained shared-residency evidence to an exact, selected node day for reporting."""

from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from aris.modules.lyra.coverage_rollup import CoverageDuration, CoverageState
from aris.modules.lyra.daily_aggregate_schemas import DailyRollup, source_summary_fingerprint
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.shared_day_evidence import SharedDayEvidence
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.weekly_from_daily import DailyWindowReference, WeeklySourceDay
from aris.modules.lyra.window_schemas import MAX_WINDOW_CELLS, MICROSECOND, WindowCoverageCell
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow

MAX_DAY_EVIDENCE = 16
MAX_DAY_INTERVALS = 16384
MAX_MEMBER_INTERVALS = 65536
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
DurationKey = tuple[str, CoverageState, UUID | None, tuple[UUID, ...]]


class SharedDayRevision(IntervalContract):
    assessment_scope: Literal["historical_shared_day_revision"] = "historical_shared_day_revision"
    quota_usage_available: Literal[False] = False
    node_id: str
    original: DailyWindowReference
    selected: WeeklySourceDay
    evidence_fingerprints: tuple[Digest, ...] = Field(min_length=1, max_length=MAX_DAY_EVIDENCE)
    original_recorded_microseconds: int = Field(ge=0, strict=True)
    selected_recorded_microseconds: int = Field(ge=0, strict=True)
    selected_verified_microseconds: int = Field(ge=0, strict=True)
    source_prefix_complete: bool
    durations: tuple[CoverageDuration, ...] = Field(max_length=MAX_DAY_INTERVALS + MAX_WINDOW_CELLS)
    fingerprint: Digest

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "historical_shared_day_revision", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact(self) -> "SharedDayRevision":
        if (
            self.evidence_fingerprints != tuple(sorted(set(self.evidence_fingerprints)))
            or len({_duration_key(row) for row in self.durations}) != len(self.durations)
            or self.selected_verified_microseconds > self.selected_recorded_microseconds
            or self.selected_verified_microseconds > self.verified_microseconds
            or self.content_fingerprint() != self.fingerprint
        ):
            raise ValueError("Shared day revision differs from its bounded sources")
        return self

    @property
    def verified_microseconds(self) -> int:
        return sum(row.microseconds for row in self.durations if row.state == "recorded")

    def verified_member_microseconds(self, member_id: UUID) -> int:
        return sum(
            row.microseconds for row in self.durations if member_id in row.credited_owner_ids
        )

    @property
    def unknown_gpu_microseconds(self) -> int:
        return sum(row.microseconds for row in self.durations if row.state == "unknown")

    @property
    def coverage(self) -> Literal["complete", "partial", "unknown"]:
        if self.source_prefix_complete and all(
            row.state not in {"unknown", "uncovered"} for row in self.durations
        ):
            return "complete"
        return (
            "partial"
            if any(row.state in {"recorded", "observed_idle"} for row in self.durations)
            else "unknown"
        )


def _duration_key(row: WindowCoverageCell | CoverageDuration) -> DurationKey:
    return row.gpu_uuid, row.state, row.owner_id, row.shared_owner_ids


def _selected_unknown_ranges(
    cells: tuple[WindowCoverageCell, ...],
) -> dict[str, list[tuple[datetime, datetime]]]:
    ranges: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for cell in cells:
        if cell.state != "unknown" or cell.reason != "MULTIPLE_OWNERS" or cell.credited_owner_ids:
            continue
        spans = ranges[cell.gpu_uuid]
        if spans and spans[-1][1] == cell.start_at:
            spans[-1] = spans[-1][0], cell.end_at
        else:
            spans.append((cell.start_at, cell.end_at))
    return ranges


def revise_shared_day(
    *,
    original: StoredUsageWindow,
    selected: StoredUsageWindow,
    selected_day: WeeklySourceDay,
    rollup: DailyRollup,
    evidence: tuple[SharedDayEvidence, ...],
    previous: SharedDayRevision | None = None,
) -> SharedDayRevision:
    """Recompute from the selection and the full retained evidence set, never from delta totals."""
    if (
        not 1 <= len(evidence) <= MAX_DAY_EVIDENCE
        or sum(len(value.intervals) for value in evidence) > MAX_DAY_INTERVALS
        or sum(len(value.original_cells) for value in evidence) > MAX_WINDOW_CELLS
        or sum(len(span.confirmed_members) for item in evidence for span in item.intervals)
        > MAX_MEMBER_INTERVALS
    ):
        raise ValueError("Shared day evidence exceeds the single-day review budget")
    same_snapshot = selected is original
    original = StoredUsageWindow.model_validate_json(original.model_dump_json())
    selected = (
        original
        if same_snapshot
        else StoredUsageWindow.model_validate_json(selected.model_dump_json())
    )
    rollup = type(rollup).model_validate_json(rollup.model_dump_json())
    base = selected.window
    old = original.window
    query = base.query
    day = query.start_at.astimezone(ZoneInfo(query.timezone)).date()
    if (
        selected_day.day != day
        or calendar_boundaries(day, day, query.timezone) != (query.start_at, query.end_at)
        or old.query != query
        or old.configuration != base.configuration
        or old.configuration.trace.continuity.owner_accounting != "exclusive"
        or old.identity_revision is None
        or old.identity_revision != base.identity_revision
        or base.source.read_at < old.source.read_at
        or base.read_at < old.read_at
        or old.source.read_at < query.end_at
        or rollup.grain != "day"
        or rollup.detail_scope != "node"
        or rollup.bucket_coverage != "node_cells"
        or rollup.query != query
        or query.owner_id is not None
        or len(rollup.buckets) != 1
        or (
            rollup.buckets[0].local_period_start,
            rollup.buckets[0].start_at,
            rollup.buckets[0].end_at,
        )
        != (day, query.start_at, query.end_at)
        or (selected_day.snapshot_id, selected_day.snapshot_fingerprint, selected_day.coverage)
        != (selected.request.id, selected.fingerprint, base.coverage)
        or (rollup.snapshot_id, rollup.snapshot_fingerprint, rollup.coverage)
        != (selected.request.id, selected.fingerprint, base.coverage)
        or selected_day.rollup_fingerprint != source_summary_fingerprint(rollup)
        or rollup.fingerprint != rollup.content_fingerprint()
        or (
            rollup.recorded_microseconds,
            rollup.verified_usage_microseconds,
            rollup.total_usage_microseconds,
            rollup.source_prefix_complete,
        )
        != (
            base.recorded_microseconds,
            base.verified_usage_microseconds,
            base.total_usage_microseconds,
            base.source_prefix_complete,
        )
    ):
        raise ValueError("Published day, original method or daily evidence binding differs")
    totals: dict[DurationKey, int] = defaultdict(int)
    for cell in base.cells:
        totals[_duration_key(cell)] += cell.microseconds
    saved_totals = {_duration_key(row): row.microseconds for row in rollup.buckets[0].durations}
    if totals != saved_totals or len(saved_totals) != len(rollup.buckets[0].durations):
        raise ValueError("Selected daily rollup differs from the published snapshot cells")
    method = residency_fingerprint(
        old.configuration.trace.continuity.model_copy(
            update={"owner_accounting": "independent_users"}
        ),
        old.configuration.trace.formation,
    )
    original_cells = set(old.cells)
    unknown_ranges = _selected_unknown_ranges(base.cells)
    starts = {gpu: [start for start, _ in spans] for gpu, spans in unknown_ranges.items()}
    applied: set[WindowCoverageCell] = set()
    fingerprints: set[str] = set()
    for item in evidence:
        item = SharedDayEvidence.model_validate_json(item.model_dump_json())
        if (
            item.request.snapshot_id != original.request.id
            or item.request.expected_snapshot_fingerprint != original.fingerprint
            or item.request.node_id != query.node_id
            or item.request.last_seq
            > min(old.source.highest_committed_seq, base.source.highest_committed_seq)
            or item.as_of != old.read_at
            or item.method_fingerprint != method
            or item.identity_revision != old.identity_revision
        ):
            raise ValueError("Shared evidence does not match the original day and method")
        if item.fingerprint in fingerprints:
            continue
        fingerprints.add(item.fingerprint)
        for cell in item.original_cells:
            index = bisect_right(starts.get(cell.gpu_uuid, ()), cell.start_at) - 1
            if (
                cell not in original_cells
                or cell in applied
                or index < 0
                or cell.end_at > unknown_ranges[cell.gpu_uuid][index][1]
            ):
                raise ValueError(
                    "Shared evidence overlaps or differs from the original or selected unknown cell"
                )
            applied.add(cell)
        for span in item.intervals:
            members = span.confirmed_members
            if not members:
                continue
            amount = (span.end_at - span.start_at) // MICROSECOND
            totals[span.gpu_uuid, "unknown", None, ()] -= amount
            if span.all_owners_confirmed:
                totals[span.gpu_uuid, "recorded", members[0], members[1:]] += amount
            else:
                totals[span.gpu_uuid, "unknown", None, members] += amount
    original_ref = DailyWindowReference(
        snapshot_id=original.request.id, snapshot_fingerprint=original.fingerprint
    )
    if previous is not None and (
        previous.original != original_ref
        or previous.selected != selected_day
        or previous.fingerprint != previous.content_fingerprint()
        or not fingerprints.issuperset(previous.evidence_fingerprints)
    ):
        raise ValueError("Keep all previously selected shared evidence for this day")
    durations = tuple(
        CoverageDuration(
            gpu_uuid=gpu, state=state, owner_id=owner, shared_owner_ids=shared, microseconds=amount
        )
        for (gpu, state, owner, shared), amount in sorted(
            totals.items(), key=lambda pair: (pair[0][0], pair[0][1], str(pair[0][2]), pair[0][3])
        )
        if amount
    )
    draft = SharedDayRevision.model_construct(
        node_id=query.node_id,
        original=original_ref,
        selected=selected_day,
        evidence_fingerprints=tuple(sorted(fingerprints)),
        original_recorded_microseconds=old.recorded_microseconds,
        selected_recorded_microseconds=base.recorded_microseconds,
        selected_verified_microseconds=base.verified_usage_microseconds,
        source_prefix_complete=base.source_prefix_complete,
        durations=durations,
        fingerprint="0" * 64,
    )
    return SharedDayRevision.model_validate(
        {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
    )
