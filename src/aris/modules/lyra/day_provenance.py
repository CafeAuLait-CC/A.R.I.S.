"""A compact historical source header, never a replacement for interval facts."""

import json
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from aris.core.time import utc
from aris.modules.lyra.consolidated_day_schemas import ConsolidatedDayReference
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.source_prefix_schemas import SourcePrefixSelection, prefix_excludes_window
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import MAX_WINDOW_CELLS, MICROSECOND, UsageWindowQuery
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow, WindowManifestSelection
from aris.modules.vega.usage_archive_schemas import UsageArchiveHead

MAX_DAY_PROVENANCE_BYTES = 65536


class SharedCellInventory(IntervalContract):
    count: int = Field(ge=0, le=MAX_WINDOW_CELLS)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    earliest_start: AwareDatetime | None

    @classmethod
    def of(cls, keys: Iterable[tuple[str, datetime]]) -> "SharedCellInventory":
        digest = sha256()
        ordered = sorted(keys)
        for gpu, start in ordered:
            encoded = gpu.encode()
            digest.update(len(encoded).to_bytes(4, "big") + encoded)
            digest.update(utc(start).isoformat(timespec="microseconds").encode("ascii"))
        return cls(
            count=len(ordered),
            fingerprint=digest.hexdigest(),
            earliest_start=min((start for _, start in ordered), default=None),
        )


def original_shared_inventory(snapshot: StoredUsageWindow) -> SharedCellInventory | None:
    window = snapshot.window
    if (
        window.configuration.trace.continuity.owner_accounting != "exclusive"
        or not window.unknown_gpu_microseconds
    ):
        return None
    return SharedCellInventory.of(
        (cell.gpu_uuid, cell.start_at)
        for cell in window.cells
        if cell.state == "unknown" and cell.reason == "MULTIPLE_OWNERS"
    )


class DaySnapshotProvenance(SourcePrefixSelection):
    assessment_scope: Literal["fixed_day_snapshot_provenance"] = "fixed_day_snapshot_provenance"
    interval_details_available: Literal[False] = False
    deletion_enabled: Literal[False] = False
    snapshot_id: UUID
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    event_id: UUID
    created_at: AwareDatetime
    query: UsageWindowQuery
    configuration: ProcessingCoverageConfiguration
    source: UsageArchiveHead
    ledger: UsageLedgerHead
    identity_revision: int | None = Field(ge=1)
    source_prefix_complete: bool
    coverage: Literal["complete", "partial", "unknown"]
    recorded_microseconds: int = Field(ge=0)
    verified_usage_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    covered_gpu_microseconds: int = Field(ge=0)
    unknown_gpu_microseconds: int = Field(ge=0)
    uncovered_gpu_microseconds: int = Field(ge=0)
    read_at: AwareDatetime
    interval_cells: int = Field(ge=1, le=8192)
    interval_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    manifest_count: int = Field(ge=0, le=4096)
    manifests_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    selected_manifests_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_canonical_bytes: int = Field(ge=1, le=8388608)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    consolidated_source: ConsolidatedDayReference | None = None
    shared_inventory: SharedCellInventory | None = None

    @model_serializer(mode="wrap")
    def preserve_replayed_header(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = super().serialize_prefix(handler)
        if self.consolidated_source is None:
            data.pop("consolidated_source", None)
        if self.shared_inventory is None:
            data.pop("shared_inventory", None)
        return data

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "day_snapshot_provenance", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_header(self) -> "DaySnapshotProvenance":
        query = self.query
        day = query.start_at.astimezone(ZoneInfo(query.timezone)).date()
        bounds = calendar_boundaries(day, day, query.timezone)
        complete = (
            self.source_prefix_complete
            and self.unknown_gpu_microseconds == self.uncovered_gpu_microseconds == 0
        )
        expected_coverage = (
            "complete" if complete else "partial" if self.covered_gpu_microseconds else "unknown"
        )
        if (
            (
                self.shared_inventory is not None
                and (
                    self.configuration.trace.continuity.owner_accounting != "exclusive"
                    or not self.unknown_gpu_microseconds
                    or self.shared_inventory.count > self.interval_cells
                    or (self.shared_inventory.count == 0)
                    != (self.shared_inventory.earliest_start is None)
                    or (
                        self.shared_inventory.earliest_start is not None
                        and not query.start_at
                        <= self.shared_inventory.earliest_start
                        < query.end_at
                    )
                )
            )
            or query.owner_id is not None
            or (query.start_at, query.end_at) != (bounds[0], bounds[-1])
            or query.node_id != self.configuration.trace.node_id
            or self.ledger.node_id != query.node_id
            or (self.source.query.agent_id, self.source.query.node_id)
            != (self.configuration.trace.agent_id, query.node_id)
            or self.created_at < self.read_at
            or self.read_at < max(query.end_at, self.source.read_at)
            or self.covered_gpu_microseconds
            + self.unknown_gpu_microseconds
            + self.uncovered_gpu_microseconds
            != len(self.configuration.gpu_uuids) * ((query.end_at - query.start_at) // MICROSECOND)
            or self.verified_usage_microseconds > self.covered_gpu_microseconds
            or self.verified_usage_microseconds > self.recorded_microseconds
            or self.coverage != expected_coverage
            or self.total_usage_microseconds
            != (self.verified_usage_microseconds if complete else None)
            or not prefix_excludes_window(
                self.prefix_checkpoint,
                configuration_fingerprint=self.configuration.trace.fingerprint,
                start_at=query.start_at,
                ceiling=self.source.highest_committed_seq,
                read_at=self.read_at,
            )
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > MAX_DAY_PROVENANCE_BYTES
        ):
            raise ValueError("Daily provenance differs from its fixed source header")
        return self


def _rows_fingerprint(kind: str, rows: Sequence[IntervalContract]) -> str:
    raw = json.dumps(
        [row.model_dump(mode="json") for row in rows],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return trace_fingerprint(kind, raw)


def selected_manifests_fingerprint(rows: Sequence[WindowManifestSelection]) -> str:
    ordered: list[WindowManifestSelection] = sorted(rows, key=lambda row: str(row.id))
    return _rows_fingerprint("day_snapshot_selected_manifests", ordered)


def capture_day_provenance(snapshot: StoredUsageWindow) -> DaySnapshotProvenance:
    # Revalidate even model_copy/model_construct inputs before preserving their authority.
    snapshot = StoredUsageWindow.model_validate(snapshot.model_dump(mode="json"))
    window = snapshot.window
    fields = {
        name: getattr(window, name)
        for name in (
            "query",
            "configuration",
            "source",
            "ledger",
            "identity_revision",
            "source_prefix_complete",
            "coverage",
            "recorded_microseconds",
            "verified_usage_microseconds",
            "total_usage_microseconds",
            "covered_gpu_microseconds",
            "unknown_gpu_microseconds",
            "uncovered_gpu_microseconds",
            "read_at",
        )
    }
    draft = DaySnapshotProvenance.model_construct(
        **fields,
        prefix_checkpoint=window.prefix_checkpoint,
        snapshot_id=snapshot.request.id,
        snapshot_fingerprint=snapshot.fingerprint,
        event_id=snapshot.event_id,
        created_at=snapshot.created_at.astimezone(UTC),
        interval_cells=len(window.cells),
        interval_fingerprint=_rows_fingerprint("day_snapshot_intervals", window.cells),
        manifest_count=len(window.manifests),
        manifests_fingerprint=_rows_fingerprint("day_snapshot_manifests", window.manifests),
        selected_manifests_fingerprint=selected_manifests_fingerprint(snapshot.request.manifests),
        original_canonical_bytes=len(canonical_trace(snapshot).encode()),
        consolidated_source=ConsolidatedDayReference.of(snapshot.consolidation)
        if snapshot.consolidation is not None
        else None,
        shared_inventory=original_shared_inventory(snapshot),
        fingerprint="0" * 64,
    )
    return DaySnapshotProvenance.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
