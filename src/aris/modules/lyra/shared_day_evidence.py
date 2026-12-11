"""Read-only comparison of historical exclusive-owner cells against independent residency."""

import hashlib
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.residency_attribution import ResidencyAttributionService
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import WindowCoverageCell
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow
from aris.modules.vega.usage_archive_schemas import (
    MAX_ARCHIVE_SEQ,
    UsageArchiveQuery,
)
from aris.modules.vega.usage_archive_service import VegaUsageArchive

MAX_SOURCE_REPORTS = 512


class SharedDayEvidenceRequest(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128)
    snapshot_id: UUID
    expected_snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    first_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)
    last_seq: int = Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True)

    @model_validator(mode="after")
    def bounded_source(self) -> "SharedDayEvidenceRequest":
        if not 1 <= self.last_seq - self.first_seq + 1 <= MAX_SOURCE_REPORTS:
            raise ValueError("Select a bounded contiguous range of original reports")
        return self


class SharedDayInterval(IntervalContract):
    gpu_uuid: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    confirmed_members: tuple[UUID, ...] = Field(max_length=128)
    all_owners_confirmed: bool

    @model_validator(mode="after")
    def valid_span(self) -> "SharedDayInterval":
        if (
            self.start_at >= self.end_at
            or tuple(sorted(set(self.confirmed_members))) != self.confirmed_members
            or (self.all_owners_confirmed and not self.confirmed_members)
        ):
            raise ValueError("Shared residency requires a positive span and unique members")
        return self


class SharedDayEvidence(IntervalContract):
    assessment_scope: Literal["historical_shared_residency_candidates"] = (
        "historical_shared_residency_candidates"
    )
    request: SharedDayEvidenceRequest
    source_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    method_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    identity_revision: int = Field(ge=1)
    as_of: AwareDatetime
    original_cells: tuple[WindowCoverageCell, ...] = Field(min_length=1, max_length=8192)
    intervals: tuple[SharedDayInterval, ...] = Field(min_length=1, max_length=16384)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "historical_shared_day", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_partition(self) -> "SharedDayEvidence":
        for previous, current in pairwise(self.original_cells):
            if (previous.gpu_uuid, previous.end_at) > (current.gpu_uuid, current.start_at):
                raise ValueError("Original cells must be ordered and disjoint on each GPU")
        intervals = iter(self.intervals)
        for cell in self.original_cells:
            if (
                cell.state != "unknown"
                or cell.reason != "MULTIPLE_OWNERS"
                or cell.credited_owner_ids
            ):
                raise ValueError("Only an original multiple-owner interval can be reviewed")
            cursor = cell.start_at
            while cursor < cell.end_at:
                item = next(intervals, None)
                if (
                    item is None
                    or item.gpu_uuid != cell.gpu_uuid
                    or item.start_at != cursor
                    or item.end_at > cell.end_at
                ):
                    raise ValueError("Shared evidence must partition each original interval")
                cursor = item.end_at
        if next(intervals, None) is not None or self.content_fingerprint() != self.fingerprint:
            raise ValueError("Shared evidence differs from its captured intervals")
        return self


def collect_shared_day_evidence(
    db: Session,
    request: SharedDayEvidenceRequest,
    saved: StoredUsageWindow,
    archive: VegaUsageArchive,
    attribution: ResidencyAttributionService,
) -> SharedDayEvidence:
    """Caller authorizes the node. This projection never posts usage or updates the snapshot."""
    window = saved.window
    config = window.configuration.trace
    day = window.query.start_at.astimezone(ZoneInfo(window.query.timezone)).date()
    day_bounds = calendar_boundaries(day, day, window.query.timezone)
    if (
        request.snapshot_id != saved.request.id
        or request.expected_snapshot_fingerprint != saved.fingerprint
        or request.node_id != window.query.node_id
        or (window.query.start_at, window.query.end_at) != (day_bounds[0], day_bounds[-1])
        or window.source.read_at < window.query.end_at
        or window.query.owner_id is not None
        or config.continuity.owner_accounting != "exclusive"
        or window.identity_revision is None
        or request.last_seq > window.source.highest_committed_seq
    ):
        raise DomainError(
            "CONFLICT", "Historical source differs from the selected node window", 409
        )

    source_hash = hashlib.sha256(b"aris.lyra.historical_shared_source\x00")
    facts = []
    cursor = request.first_seq - 1
    while cursor < request.last_seq:
        page = archive.page_in_transaction(
            db,
            UsageArchiveQuery(
                agent_id=config.agent_id,
                node_id=request.node_id,
                after_seq=cursor,
                through_seq=request.last_seq,
                limit=64,
            ),
        )
        if page.state == "gap" or not page.items:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Original shared residency sources are incomplete", 503
            )
        for item in page.items:
            if item.reference.received_at > window.source.read_at:
                raise DomainError(
                    "CONFLICT", "A source was received after the original freeze", 409
                )
            source_hash.update(bytes.fromhex(item.reference.fingerprint))
            if item.observation is not None:
                facts.append(item.observation)
        cursor = page.next_after_seq

    times = [fact.compute_observed_at for fact in facts]
    if len(times) < 4 or times != sorted(times):
        raise DomainError("CONFLICT", "The source lacks ordered flanking compute samples", 409)
    cells = tuple(
        c
        for c in window.cells
        if c.reason == "MULTIPLE_OWNERS"
        and c.state == "unknown"
        and c.start_at < times[-1]
        and c.end_at > times[0]
    )
    unique = sorted(set(times))
    if (
        not cells
        or len(unique) < 4
        or unique[1] != min(c.start_at for c in cells)
        or unique[-2] != max(c.end_at for c in cells)
        or any(c.start_at not in unique or c.end_at not in unique for c in cells)
    ):
        raise DomainError(
            "CONFLICT",
            "Select the shared intervals and one adjacent compute sample on each side",
            409,
        )

    continuity = config.continuity.model_copy(update={"owner_accounting": "independent_users"})
    analysis = attribution.analyze_in_transaction(
        db,
        facts,
        continuity=continuity,
        formation=config.formation,
        as_of=window.read_at,
        through_revision=window.identity_revision,
    )
    # Deduplicate aliases of the same platform member within a physical edge.
    keys = {c.gpu_uuid for c in cells}
    credits: dict[str, dict[tuple[datetime, datetime], set[UUID]]] = defaultdict(dict)
    uncertain: set[tuple[str, datetime, datetime]] = set()
    for run, assignment in zip(analysis.residency.sessions, analysis.attributions, strict=True):
        if run.gpu_uuid not in keys:
            continue
        for edge in run.evidence:
            left, right = edge.previous.compute_observed_at, edge.current.compute_observed_at
            members = credits[run.gpu_uuid].setdefault((left, right), set())
            if (
                assignment.state == "attributed_candidate"
                and assignment.identity.user_id is not None
            ):
                members.add(assignment.identity.user_id)
            else:
                uncertain.add((run.gpu_uuid, left, right))

    intervals: list[SharedDayInterval] = []
    for cell in cells:
        points = [t for t in unique if cell.start_at <= t <= cell.end_at]
        first = len(intervals)
        for left, right in pairwise(points):
            owners = tuple(sorted(credits[cell.gpu_uuid].get((left, right), set())))
            complete = bool(owners) and (cell.gpu_uuid, left, right) not in uncertain
            if len(intervals) > first and (
                intervals[-1].confirmed_members,
                intervals[-1].all_owners_confirmed,
            ) == (owners, complete):
                intervals[-1] = intervals[-1].model_copy(update={"end_at": right})
            else:
                intervals.append(
                    SharedDayInterval(
                        gpu_uuid=cell.gpu_uuid,
                        start_at=left,
                        end_at=right,
                        confirmed_members=owners,
                        all_owners_confirmed=complete,
                    )
                )
    draft = SharedDayEvidence.model_construct(
        request=request,
        source_fingerprint=source_hash.hexdigest(),
        method_fingerprint=residency_fingerprint(continuity, config.formation),
        identity_revision=window.identity_revision,
        as_of=window.read_at,
        original_cells=cells,
        intervals=tuple(intervals),
        fingerprint="0" * 64,
    )
    return SharedDayEvidence.model_validate(
        {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
    )
