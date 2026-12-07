"""Compose source diagnostics and current accounting without filling unknown time with zero."""

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_ledger import (
    CoverageLedger,
    CoverageLedgerEntry,
    original_coverage_ledger,
)
from aris.modules.lyra.coverage_schemas import (
    CoverageIdentity,
    ProcessingCoverageAnalysis,
    ProcessingCoverageConfiguration,
    StoredProcessingCoverage,
    coverage_identity_key,
)
from aris.modules.lyra.ledger_schemas import UsageLedgerEntry, UsageLedgerHead
from aris.modules.lyra.source_prefix_schemas import SourcePrefixReference
from aris.modules.lyra.trace_attestation_schemas import StoredTraceAttestation
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.window_schemas import (
    MAX_WINDOW_CELLS,
    MAX_WINDOW_MANIFESTS,
    MAX_WINDOW_SOURCE_BYTES,
    MAX_WINDOW_SOURCE_CELLS,
    MICROSECOND,
    CoverageManifestReference,
    SampledUsageWindow,
    UsageWindowQuery,
    WindowCoverageCell,
    usage_window_fingerprint,
)
from aris.modules.vega.usage_archive_schemas import UsageArchiveHead

SAMPLED_IDLE = "SAMPLED_IDLE"


@dataclass(frozen=True)
class _Candidate:
    gpu_uuid: str
    start_at: datetime
    end_at: datetime
    state: str
    reason: str
    owner_id: UUID | None
    entry_id: UUID | None
    credited_owner_ids: tuple[UUID, ...] = ()
    shared_entry_ids: tuple[UUID, ...] = ()


def _prefix(
    manifests: tuple[StoredProcessingCoverage, ...],
    config: ProcessingCoverageConfiguration,
    source: UsageArchiveHead,
    ledger: UsageLedgerHead,
    ledger_context: CoverageLedger,
    read_at: datetime,
    prefix_checkpoint: SourcePrefixReference | None,
    start_at: datetime,
) -> bool:
    if prefix_checkpoint is not None and (
        prefix_checkpoint.configuration_fingerprint != config.trace.fingerprint
        or prefix_checkpoint.last_seq > source.highest_committed_seq
        or prefix_checkpoint.created_at > read_at
        or (
            prefix_checkpoint.max_observed_at is not None
            and prefix_checkpoint.max_observed_at >= start_at
        )
    ):
        raise DomainError("CONFLICT", "Source prefix is not excluded from this window", 409)
    attestations: dict[UUID, StoredTraceAttestation] = {}
    windows: dict[UUID, list[tuple[datetime, datetime]]] = defaultdict(list)
    seen = set()
    source_bytes = 0
    for manifest in manifests:
        raw = canonical_trace(manifest)
        source_bytes += len(raw.encode())
        if source_bytes > MAX_WINDOW_SOURCE_BYTES:
            raise DomainError(
                "USAGE_REPORT_TOO_LARGE", "Window source manifests exceed the byte budget", 503
            )
        StoredProcessingCoverage.model_validate_json(raw)
        analysis, request = manifest.analysis, manifest.analysis.request
        proof = analysis.attestation
        if (
            request.id in seen
            or analysis.configuration != config
            or manifest.created_at > read_at
            or request.ledger.revision > ledger.revision
            or (request.ledger.revision > 0 and not ledger_context.contains(request.ledger))
            or proof.last_seq > source.highest_committed_seq
        ):
            raise DomainError("CONFLICT", "Window manifest scope or committed prefix differs", 409)
        seen.add(request.id)
        if proof.request.id in attestations and attestations[proof.request.id] != proof:
            raise DomainError("CONFLICT", "Window source attestations disagree", 409)
        attestations[proof.request.id] = proof
        windows[proof.request.id].append((request.start_at, request.end_at))
    for values in windows.values():
        ordered = sorted(values)
        if any(
            previous[1] > following[0]
            for previous, following in zip(ordered, ordered[1:], strict=False)
        ):
            raise DomainError(
                "CONFLICT", "Select nonoverlapping versions for each source segment", 409
            )
    expected = (
        prefix_checkpoint.last_seq if prefix_checkpoint else config.trace.initial_after_seq
    ) + 1
    revision = (prefix_checkpoint.through_revision if prefix_checkpoint else 0) + 1
    previous_id = prefix_checkpoint.attestation_id if prefix_checkpoint else None
    previous_fingerprint = prefix_checkpoint.attestation_fingerprint if prefix_checkpoint else None
    complete = True
    for proof in sorted(attestations.values(), key=lambda value: value.first_seq):
        if (
            proof.first_seq != expected
            or proof.revision != revision
            or proof.previous_id != previous_id
            or proof.previous_fingerprint != previous_fingerprint
        ):
            complete = False
        expected, revision = proof.last_seq + 1, proof.revision + 1
        previous_id, previous_fingerprint = proof.request.id, proof.fingerprint
    return complete and expected == source.highest_committed_seq + 1


def _candidates(
    manifests: tuple[StoredProcessingCoverage | ProcessingCoverageAnalysis, ...],
    active: tuple[CoverageLedgerEntry, ...],
    identities: tuple[CoverageIdentity, ...],
    identity_revision: int | None,
    read_at: datetime,
    config: ProcessingCoverageConfiguration,
) -> tuple[tuple[_Candidate, ...], tuple[tuple[datetime, datetime], ...]]:
    analyses = tuple(
        value if isinstance(value, ProcessingCoverageAnalysis) else value.analysis
        for value in manifests
    )
    invalid = sorted({time for value in analyses for time in value.invalid_observation_times})
    hazards = tuple(
        sorted({(hazard.start_at, hazard.end_at) for value in analyses for hazard in value.hazards})
    )
    by_identity = {coverage_identity_key(value.run): value for value in identities}
    for value in identities:
        CoverageIdentity.model_validate(value.model_dump(mode="json"))
    if len(by_identity) != len(identities) or any(
        value.identity.directory_revision != identity_revision
        or value.identity.query.as_of != read_at
        for value in identities
    ):
        raise DomainError("CONFLICT", "Window identity snapshot is inconsistent", 409)
    by_entry = {entry.id: entry for entry in active}
    result = []
    for analysis in analyses:
        for cell in analysis.cells:
            if cell.state == "uncovered":
                continue  # A local source boundary may be filled by a neighbouring segment.
            state, reason = cell.state, cell.reason
            owner, entry_id = cell.owner_id, None
            credited: set[UUID] = set()
            shared_entries: set[UUID] = set()
            if cell.previous is not None and cell.current is not None:
                first = analysis.observations[cell.previous].compute_observed_at
                last = analysis.observations[cell.current].compute_observed_at
                index = bisect_left(invalid, first)
                if index < len(invalid) and invalid[index] <= last:
                    state, reason = "unknown", "INVALID_SOURCE_OBSERVATION"
            if state == "recorded":
                assert cell.recording_index is not None and cell.identity_index is not None
                reference = analysis.recordings[cell.recording_index]
                entry_id = reference.entry_id
                entry = by_entry.get(entry_id)
                parent = analysis.identities[cell.identity_index].run
                identity = by_identity.get(coverage_identity_key(parent))
                if entry is None:
                    state, reason = "unknown", "REVERSED_AWAITING_REVIEW"
                elif (
                    entry.fingerprint != reference.entry_fingerprint
                    or entry.measurement.owner_id != owner
                    or entry.measurement.gpu_uuid != cell.gpu_uuid
                    or entry.measurement.model != parent.model
                    or entry.measurement.timing_fingerprint != config.recording.timing_fingerprint
                ):
                    raise DomainError(
                        "CONFLICT", "Window recorded entry differs from its receipt", 409
                    )
                elif identity is not None and identity.run != parent:
                    raise DomainError(
                        "CONFLICT", "Window identity does not assess the whole closed parent", 409
                    )
                elif identity is None or identity.identity.status != "resolved":
                    state, reason = "unknown", "IDENTITY_UNRESOLVED"
                elif identity.identity.user_id != owner:
                    state, reason = "unknown", "LEDGER_IDENTITY_OR_METHOD_CONFLICT"
                else:
                    assert owner is not None
                    credited.add(owner)
            if reason != "INVALID_SOURCE_OBSERVATION":
                for shared in cell.shared_owners:
                    reference = analysis.recordings[shared.recording_index]
                    entry = by_entry.get(reference.entry_id)
                    parent = analysis.identities[shared.identity_index].run
                    identity = by_identity.get(coverage_identity_key(parent))
                    valid = (
                        entry is not None
                        and entry.fingerprint == reference.entry_fingerprint
                        and entry.measurement.owner_id == shared.owner_id
                        and entry.measurement.gpu_uuid == cell.gpu_uuid
                        and entry.measurement.model == parent.model
                        and entry.measurement.timing_fingerprint
                        == config.recording.timing_fingerprint
                        and identity is not None
                        and identity.run == parent
                        and identity.identity.status == "resolved"
                        and identity.identity.user_id == shared.owner_id
                    )
                    if valid:
                        credited.add(shared.owner_id)
                        shared_entries.add(reference.entry_id)
                    elif state == "recorded":
                        state, reason = "unknown", "SHARED_IDENTITY_OR_RECORDING_UNAVAILABLE"
            result.append(
                _Candidate(
                    cell.gpu_uuid,
                    cell.start_at,
                    cell.end_at,
                    state,
                    reason,
                    owner if state == "recorded" else None,
                    entry_id,
                    tuple(sorted(credited, key=str)),
                    tuple(sorted(shared_entries, key=str)),
                )
            )
    return tuple(result), hazards


def _gpu_cells(
    gpu: str,
    query: UsageWindowQuery,
    config: ProcessingCoverageConfiguration,
    sources: tuple[_Candidate, ...],
    hazards: tuple[tuple[datetime, datetime], ...],
    active: tuple[CoverageLedgerEntry, ...],
    reversed_entries: tuple[CoverageLedgerEntry, ...],
    global_reason: str | None,
    *,
    sampled_boundaries: bool,
) -> list[WindowCoverageCell]:
    candidates = [value for value in sources if value.gpu_uuid == gpu]
    measurements = [entry for entry in active if entry.measurement.gpu_uuid == gpu]
    reversals = [
        entry.measurement for entry in reversed_entries if entry.measurement.gpu_uuid == gpu
    ]
    events: dict[datetime, list[tuple[int, int, bool]]] = defaultdict(list)
    events[query.start_at], events[query.end_at] = [], []

    def add(group: int, index: int, start: datetime, end: datetime) -> None:
        first, last = max(start, query.start_at), min(end, query.end_at)
        if first < last:
            events[first].append((group, index, True))
            events[last].append((group, index, False))

    for index, cell in enumerate(candidates):
        add(0, index, cell.start_at, cell.end_at)
    for index, measurement in enumerate(measurements):
        value = measurement.measurement
        add(1, index, value.start_at, value.end_at)
    for index, value in enumerate(reversals):
        add(2, index, value.start_at, value.end_at)
    for index, (start, end) in enumerate(hazards):
        add(3, index, start, end)
    if query.start_at < config.recording.recording_start_at < query.end_at:
        events[config.recording.recording_start_at]  # A boundary, without inventing a source event.
    positions = sorted(events)
    present: list[set[int]] = [set(), set(), set(), set()]
    result: list[WindowCoverageCell] = []
    for start, end in zip(positions, positions[1:], strict=False):
        for group, index, adding in events[start]:
            if adding:
                present[group].add(index)
            else:
                present[group].remove(index)
        state, reason, owner = "uncovered", "SOURCE_BOUNDARY_NOT_OBSERVED", None
        credited: tuple[UUID, ...] = ()
        if start < config.recording.recording_start_at:
            reason = "BEFORE_RECORDING_START"
        elif global_reason is not None:
            state, reason = "unknown", global_reason
        elif present[3]:
            state, reason = "unknown", "SOURCE_TIME_OR_QUALITY_UNCERTAIN"
        elif len(present[0]) > 1:
            state, reason = "unknown", "SOURCE_TIME_OVERLAP"
        elif present[0]:
            cell = candidates[next(iter(present[0]))]
            state, reason, owner = cell.state, cell.reason, cell.owner_id
            credited = cell.credited_owner_ids
            if state == "observed_idle" and (present[1] or present[2]):
                state, reason = "unknown", "LEDGER_SOURCE_CONFLICT"
            elif state == "recorded" and {measurements[index].id for index in present[1]} != {
                cell.entry_id,
                *cell.shared_entry_ids,
            }:
                state, reason, owner = "unknown", "LEDGER_SOURCE_CONFLICT", None
                credited = ()
            # A valid start/stop edge is outside the sampled process residency.
            elif (
                sampled_boundaries
                and not present[1]
                and not present[2]
                and (state == "observed_idle" or (state, reason) == ("unknown", "USAGE_TRANSITION"))
            ):
                state, reason = "observed_idle", SAMPLED_IDLE
        output = WindowCoverageCell(
            gpu_uuid=gpu,
            start_at=start,
            end_at=end,
            state=state,
            reason=reason,
            owner_id=owner,
            shared_owner_ids=tuple(value for value in credited if value != owner),
        )
        if result and (
            result[-1].state,
            result[-1].reason,
            result[-1].owner_id,
            result[-1].shared_owner_ids,
        ) == (
            state,
            reason,
            owner,
            output.shared_owner_ids,
        ):
            result[-1] = result[-1].model_copy(update={"end_at": end})
        else:
            result.append(output)
            if len(result) > MAX_WINDOW_CELLS:
                raise DomainError(
                    "USAGE_REPORT_TOO_LARGE", "Window has too many coverage changes", 503
                )
    return result


def sampled_usage_window(
    query: UsageWindowQuery,
    configuration: ProcessingCoverageConfiguration,
    source: UsageArchiveHead,
    ledger: UsageLedgerHead,
    entries: tuple[UsageLedgerEntry, ...],
    manifests: tuple[StoredProcessingCoverage, ...],
    identities: tuple[CoverageIdentity, ...],
    *,
    identity_revision: int | None,
    read_at: datetime,
    prefix_checkpoint: SourcePrefixReference | None = None,
    ledger_context: CoverageLedger | None = None,
    sampled_boundaries: bool = False,
    ledger_anchor: UsageLedgerHead | None = None,
) -> SampledUsageWindow:
    if read_at.tzinfo is None or read_at.utcoffset() is None:
        raise ValueError("usage window requires an aware read time")
    read_at = read_at.astimezone(UTC)
    query = UsageWindowQuery.model_validate(query.model_dump(mode="json"))
    configuration = ProcessingCoverageConfiguration.model_validate(
        configuration.model_dump(mode="json")
    )
    source = UsageArchiveHead.model_validate(source.model_dump(mode="json"))
    if (
        len(manifests) > MAX_WINDOW_MANIFESTS
        or sum(len(value.analysis.cells) for value in manifests) > MAX_WINDOW_SOURCE_CELLS
    ):
        raise DomainError(
            "USAGE_REPORT_TOO_LARGE", "Window processing exceeds its explicit budget", 503
        )
    if (
        query.node_id != ledger.node_id
        or query.node_id != configuration.trace.node_id
        or (source.query.agent_id, source.query.node_id)
        != (configuration.trace.agent_id, query.node_id)
        or source.highest_committed_seq < configuration.trace.initial_after_seq
        or read_at < max(query.end_at, source.read_at)
    ):
        raise DomainError("CONFLICT", "Window source, ledger or time binding differs", 409)
    indexed = configuration.method == "indexed_sampled_residency_edges"
    if indexed != (ledger_context is not None):
        raise ValueError("window coverage requires its configured ledger evidence method")
    comparison = ledger_context or original_coverage_ledger(
        ledger, entries, read_at, anchor=ledger_anchor
    )
    if comparison.head != ledger or comparison.read_at != read_at or comparison.indexed != indexed:
        raise ValueError("window coverage ledger boundary differs")
    if indexed:
        selection = comparison.selection
        if (
            selection is None
            or (selection.start_at, selection.end_at) != (query.start_at, query.end_at)
            or selection.snapshot != ledger
            or selection.owner_id is not None
        ):
            raise ValueError("window ledger selection must retain every owner in its full scope")
    active = comparison.active
    prefix = _prefix(
        manifests,
        configuration,
        source,
        ledger,
        comparison,
        read_at,
        prefix_checkpoint,
        query.start_at,
    )
    candidates, hazards = _candidates(
        manifests, active, identities, identity_revision, read_at, configuration
    )
    global_reason = None if prefix else "SOURCE_PREFIX_INCOMPLETE"
    if any(
        entry.measurement.gpu_uuid not in configuration.gpu_uuids
        and entry.measurement.start_at < query.end_at
        and entry.measurement.end_at > query.start_at
        for entry in active
    ):
        global_reason = "LEDGER_GPU_INVENTORY_CONFLICT"
    cells = tuple(
        cell
        for gpu in configuration.gpu_uuids
        for cell in _gpu_cells(
            gpu,
            query,
            configuration,
            candidates,
            hazards,
            active,
            comparison.reversals,
            global_reason,
            sampled_boundaries=sampled_boundaries,
        )
    )
    if len(cells) > MAX_WINDOW_CELLS:
        raise DomainError("USAGE_REPORT_TOO_LARGE", "Window has too many coverage changes", 503)
    known = sum(cell.microseconds for cell in cells if cell.state in ("observed_idle", "recorded"))
    unknown = sum(cell.microseconds for cell in cells if cell.state == "unknown")
    uncovered = sum(cell.microseconds for cell in cells if cell.state == "uncovered")
    verified = sum(
        cell.microseconds
        for cell in cells
        if (
            cell.state == "recorded"
            if query.owner_id is None
            else query.owner_id in cell.credited_owner_ids
        )
    )
    recorded = sum(
        (min(query.end_at, value.end_at) - max(query.start_at, value.start_at)) // MICROSECOND
        for entry in active
        if (value := entry.measurement).start_at < query.end_at
        and value.end_at > query.start_at
        and (query.owner_id is None or value.owner_id == query.owner_id)
    )
    complete = prefix and unknown == uncovered == 0
    references = tuple(
        CoverageManifestReference(
            id=value.analysis.request.id,
            fingerprint=value.fingerprint,
            attestation_id=value.analysis.request.attestation_id,
            attestation_fingerprint=value.analysis.attestation.fingerprint,
            first_seq=value.analysis.attestation.first_seq,
            last_seq=value.analysis.attestation.last_seq,
        )
        for value in sorted(
            manifests,
            key=lambda value: (
                value.analysis.attestation.first_seq,
                value.analysis.request.start_at,
            ),
        )
    )
    result = SampledUsageWindow.model_construct(
        query=query,
        configuration=configuration,
        source=source,
        ledger=ledger,
        identity_revision=identity_revision,
        manifests=references,
        source_prefix_complete=prefix,
        coverage="complete" if complete else ("partial" if known else "unknown"),
        quota_usage_available=complete,
        recorded_microseconds=recorded,
        verified_usage_microseconds=verified,
        total_usage_microseconds=verified if complete else None,
        covered_gpu_microseconds=known,
        unknown_gpu_microseconds=unknown,
        uncovered_gpu_microseconds=uncovered,
        cells=cells,
        read_at=read_at,
        fingerprint="0" * 64,
        prefix_checkpoint=prefix_checkpoint,
    )
    return SampledUsageWindow.model_validate(
        {**result.model_dump(mode="json"), "fingerprint": usage_window_fingerprint(result)}
    )
