"""Preserve a historical window's original summary without retaining its interval rows."""

import json
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.source_prefix_schemas import SourcePrefixSelection, prefix_excludes_window
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import MICROSECOND, UsageWindowQuery
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow, WindowManifestSelection
from aris.modules.vega.usage_archive_schemas import UsageArchiveHead


class WindowSnapshotProvenance(SourcePrefixSelection):
    assessment_scope: Literal["fixed_window_snapshot_provenance"] = (
        "fixed_window_snapshot_provenance"
    )
    interval_details_available: Literal[False] = False
    retirement_eligibility_assessed: Literal[False] = False
    deletion_enabled: Literal[False] = False
    snapshot_id: UUID
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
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
    intervals_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    manifest_count: int = Field(ge=0, le=4096)
    manifests_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    selected_manifest_count: int = Field(ge=0, le=4096)
    selected_manifests_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_canonical_bytes: int = Field(ge=1, le=8388608)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def consolidated_source(self) -> None:
        return None

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "window_snapshot_provenance", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def fixed_origin(self) -> "WindowSnapshotProvenance":
        complete = (
            self.source_prefix_complete
            and self.unknown_gpu_microseconds == self.uncovered_gpu_microseconds == 0
        )
        expected = (
            "complete" if complete else "partial" if self.covered_gpu_microseconds else "unknown"
        )
        if (
            self.query.node_id != self.configuration.trace.node_id
            or (self.configuration.trace.agent_id, self.query.node_id)
            != (self.source.query.agent_id, self.source.query.node_id)
            or self.ledger.node_id != self.query.node_id
            or self.created_at < self.read_at
            or self.read_at < max(self.query.end_at, self.source.read_at)
            or self.verified_usage_microseconds > self.recorded_microseconds
            or self.verified_usage_microseconds > self.covered_gpu_microseconds
            or self.covered_gpu_microseconds
            + self.unknown_gpu_microseconds
            + self.uncovered_gpu_microseconds
            != len(self.configuration.gpu_uuids)
            * ((self.query.end_at - self.query.start_at) // MICROSECOND)
            or self.manifest_count != self.selected_manifest_count
            or self.coverage != expected
            or self.total_usage_microseconds
            != (self.verified_usage_microseconds if complete else None)
            or not prefix_excludes_window(
                self.prefix_checkpoint,
                configuration_fingerprint=self.configuration.trace.fingerprint,
                start_at=self.query.start_at,
                ceiling=self.source.highest_committed_seq,
                read_at=self.read_at,
            )
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 65536
        ):
            raise ValueError("Retained window header differs from its original snapshot")
        return self


def _rows_fingerprint(kind: str, rows: tuple[IntervalContract, ...]) -> str:
    body = json.dumps(
        [row.model_dump(mode="json") for row in rows],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return trace_fingerprint(kind, body)


def capture_window_provenance(value: StoredUsageWindow) -> WindowSnapshotProvenance:
    saved = StoredUsageWindow.model_validate(value.model_dump(mode="json"))
    if saved.consolidation is not None:
        raise ValueError("Consolidated reporting days retain their dedicated source header")
    window = saved.window
    fields: dict[str, Any] = {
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
    fields.update(
        snapshot_id=saved.request.id,
        snapshot_fingerprint=saved.fingerprint,
        request_fingerprint=trace_fingerprint(
            "window_snapshot_request", canonical_trace(saved.request)
        ),
        event_id=saved.event_id,
        created_at=saved.created_at,
        prefix_checkpoint=window.prefix_checkpoint,
        interval_cells=len(window.cells),
        intervals_fingerprint=_rows_fingerprint("window_snapshot_intervals", window.cells),
        manifest_count=len(window.manifests),
        manifests_fingerprint=_rows_fingerprint("window_snapshot_manifests", window.manifests),
        selected_manifest_count=len(saved.request.manifests),
        selected_manifests_fingerprint=selected_window_manifests_fingerprint(
            saved.request.manifests
        ),
        original_canonical_bytes=len(canonical_trace(saved).encode()),
    )
    unchecked = WindowSnapshotProvenance.model_construct(**fields, fingerprint="0" * 64)
    return WindowSnapshotProvenance(**fields, fingerprint=unchecked.content_fingerprint())


def selected_window_manifests_fingerprint(rows: tuple[WindowManifestSelection, ...]) -> str:
    ordered = tuple(sorted(rows, key=lambda row: str(row.id)))
    return _rows_fingerprint("window_snapshot_selected_manifests", ordered)
