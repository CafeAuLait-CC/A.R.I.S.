"""Compact one verified source segment without claiming a complete source prefix."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_ledger import indexed_coverage_ledger
from aris.modules.lyra.coverage_schemas import (
    ProcessingCoverageAnalysis,
    ProcessingCoverageConfiguration,
    ProcessingCoverageRequest,
)
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.ledger_window_read import LedgerWindowRead, window_read_fingerprint
from aris.modules.lyra.trace_attestation_schemas import StoredTraceAttestation
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_coverage import _candidates, _gpu_cells
from aris.modules.lyra.window_schemas import MAX_WINDOW_CELLS, UsageWindowQuery, WindowCoverageCell


class CoverageFragmentSource(IntervalContract):
    id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=1, strict=True)
    first_seq: int = Field(ge=1, strict=True)
    last_seq: int = Field(ge=1, strict=True)
    previous_id: UUID | None
    previous_fingerprint: str | None = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def of(cls, value: StoredTraceAttestation) -> "CoverageFragmentSource":
        return cls(
            id=value.request.id,
            fingerprint=value.fingerprint,
            revision=value.revision,
            first_seq=value.first_seq,
            last_seq=value.last_seq,
            previous_id=value.previous_id,
            previous_fingerprint=value.previous_fingerprint,
        )

    @model_validator(mode="after")
    def contiguous_source(self) -> "CoverageFragmentSource":
        if (
            not 0 <= self.last_seq - self.first_seq < 128
            or (self.previous_id is None) != (self.previous_fingerprint is None)
            or (self.revision == 1) != (self.previous_id is None)
        ):
            raise ValueError("Fragment must retain its real contiguous source segment")
        return self


class SampledCoverageFragment(IntervalContract):
    assessment_scope: Literal["one_sampled_source_fragment"] = "one_sampled_source_fragment"
    source_prefix_complete: Literal[False] = False
    quota_usage_available: Literal[False] = False
    analysis_id: UUID
    analysis_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    configuration: ProcessingCoverageConfiguration
    source: CoverageFragmentSource
    query: UsageWindowQuery
    ledger: UsageLedgerHead
    ledger_selection_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    identity_revision: int | None = Field(default=None, ge=1)
    read_at: AwareDatetime
    cells: tuple[WindowCoverageCell, ...] = Field(min_length=1, max_length=MAX_WINDOW_CELLS)
    recorded_microseconds: int = Field(ge=0, strict=True)
    unknown_gpu_microseconds: int = Field(ge=0, strict=True)
    uncovered_gpu_microseconds: int = Field(ge=0, strict=True)
    locally_complete: bool = Field(strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "sampled_coverage_fragment", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def exact_partition(self) -> "SampledCoverageFragment":
        config, query = self.configuration, self.query
        positions = {gpu: query.start_at for gpu in config.gpu_uuids}
        if (
            query.owner_id is not None
            or query.node_id != config.trace.node_id
            or self.ledger.node_id != query.node_id
            or query.end_at > self.read_at
            or self.cells
            != tuple(sorted(self.cells, key=lambda cell: (cell.gpu_uuid, cell.start_at)))
        ):
            raise ValueError("Fragment must preserve its node, complete inventory and fixed time")
        for cell in self.cells:
            if cell.gpu_uuid not in positions or cell.start_at != positions[cell.gpu_uuid]:
                raise ValueError("Fragment contains an overlap, gap or unknown GPU")
            positions[cell.gpu_uuid] = cell.end_at
        if (
            any(value != query.end_at for value in positions.values())
            or self.recorded_microseconds
            != sum(c.microseconds for c in self.cells if c.state == "recorded")
            or self.unknown_gpu_microseconds
            != sum(c.microseconds for c in self.cells if c.state == "unknown")
            or self.uncovered_gpu_microseconds
            != sum(c.microseconds for c in self.cells if c.state == "uncovered")
            or self.locally_complete
            != (self.unknown_gpu_microseconds == self.uncovered_gpu_microseconds == 0)
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Fragment differs from its own time partition and exact totals")
        return self


def sampled_coverage_fragment(
    analysis: ProcessingCoverageAnalysis, ledger: LedgerWindowRead
) -> SampledCoverageFragment:
    """Reuse the same endpoint billing semantics as final daily windows."""
    analysis = ProcessingCoverageAnalysis.model_validate(analysis.model_dump(mode="json"))
    request, config = analysis.request, analysis.configuration
    if (
        config.method != "indexed_sampled_residency_edges"
        or ledger.verification_scope != "verified_ledger_index_and_original_tail"
        or ledger.head != request.ledger
        or ledger.read_at != analysis.read_at
        or ledger.query.snapshot != request.ledger
        or ledger.query.owner_id is not None
        or (ledger.query.node_id, ledger.query.start_at, ledger.query.end_at)
        != (config.trace.node_id, request.start_at, request.end_at)
        or ledger.fingerprint != window_read_fingerprint(ledger.query, ledger.entries)
    ):
        raise DomainError(
            "CONFLICT", "Fragment requires its exact all-owner verified ledger window", 409
        )
    # A fragment deliberately omits the global source-prefix claim. Only a later
    # contiguous stream/day assembly may establish that stronger coverage.
    candidates, hazards = _candidates(
        (analysis,),
        indexed_coverage_ledger(ledger).active,
        analysis.identities,
        analysis.identity_revision,
        analysis.read_at,
        config,
    )
    query = UsageWindowQuery(
        node_id=config.trace.node_id, start_at=request.start_at, end_at=request.end_at
    )
    context = indexed_coverage_ledger(ledger)
    cells = tuple(
        cell
        for gpu in config.gpu_uuids
        for cell in _gpu_cells(
            gpu,
            query,
            config,
            candidates,
            hazards,
            context.active,
            context.reversals,
            None,
            sampled_boundaries=True,
        )
    )
    draft = SampledCoverageFragment.model_construct(
        analysis_id=request.id,
        analysis_fingerprint=analysis.fingerprint,
        configuration=config,
        source=CoverageFragmentSource.of(analysis.attestation),
        query=query,
        ledger=request.ledger,
        ledger_selection_fingerprint=ledger.fingerprint,
        identity_revision=analysis.identity_revision,
        read_at=analysis.read_at,
        cells=cells,
        recorded_microseconds=sum(c.microseconds for c in cells if c.state == "recorded"),
        unknown_gpu_microseconds=sum(c.microseconds for c in cells if c.state == "unknown"),
        uncovered_gpu_microseconds=sum(c.microseconds for c in cells if c.state == "uncovered"),
        locally_complete=not any(c.state in ("unknown", "uncovered") for c in cells),
        fingerprint="0" * 64,
    )
    return SampledCoverageFragment.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


MAX_FRAGMENT_BYTES = 4 * 1024 * 1024


class StoredCoverageFragment(IntervalContract):
    request: ProcessingCoverageRequest
    fragment: SampledCoverageFragment
    event_id: UUID
    created_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "stored_sampled_coverage_fragment", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def bound_capture(self) -> "StoredCoverageFragment":
        request, fragment = self.request, self.fragment
        if (
            request.id != fragment.analysis_id
            or request.attestation_id != fragment.source.id
            or request.expected_attestation_fingerprint != fragment.source.fingerprint
            or request.expected_configuration_fingerprint != fragment.configuration.fingerprint
            or request.ledger != fragment.ledger
            or (request.start_at, request.end_at)
            != (fragment.query.start_at, fragment.query.end_at)
            or self.created_at < fragment.read_at
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > MAX_FRAGMENT_BYTES
        ):
            raise ValueError("Stored fragment differs from its fixed capture request")
        return self


class CoverageFragmentReceipt(IntervalContract):
    stored: StoredCoverageFragment
    duplicate: bool = Field(strict=True)
