from datetime import timedelta
from uuid import uuid4

import pytest

from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.coverage_schemas import CoverageMethodHandoff
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.method_handoff import apply_method_handoff
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.trace_attestation_service import TraceAttestationService
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeRequest
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.lyra.window_schemas import WindowCoverageCell
from aris.modules.lyra.window_snapshot_schemas import CaptureUsageWindow, WindowManifestSelection
from aris.modules.lyra.window_snapshot_service import UsageWindowSnapshotService
from aris.modules.vega.usage_service import VegaUsageObservations
from tests.test_processing_coverage import attest, capture_request
from tests.test_trace_consumer import CONTEXT
from tests.test_window_snapshots import (
    adjustments,
    admin_state,
    closed,
    coverage,
    derivations,
    history_state,
    incoming_window,
    ledger,
    windows,
)

__all__ = [
    "adjustments",
    "admin_state",
    "closed",
    "coverage",
    "derivations",
    "history_state",
    "ledger",
    "windows",
]


def setup_handoff(windows, *, earlier=False):
    service = windows.service
    request = incoming_window(windows)
    if earlier:
        request = request.model_copy(
            update={
                "query": request.query.model_copy(
                    update={
                        "end_at": request.query.end_at - timedelta(seconds=15),
                    }
                ),
            }
        )
    saved = service.capture(CONTEXT, request).snapshot
    cutover = next(
        point
        for manifest in windows.manifests
        for point in manifest.analysis.observations
        if point.compute_observed_at == request.query.end_at
    )
    old = service.configuration
    rule = old.trace.continuity.model_copy(update={"owner_accounting": "independent_users"})
    trace = old.trace.model_copy(
        update={
            "continuity": rule,
            "consumer_id": "handoff-test",
            "source_ref": "handoff-test",
            "initial_after_seq": cutover.seq - 1,
        }
    )
    recording = old.recording.model_copy(
        update={
            "source_ref": "handoff-test",
            "recording_start_at": cutover.compute_observed_at,
            "timing_fingerprint": residency_fingerprint(rule, old.trace.formation),
        }
    )
    config = type(old).model_validate(
        {
            **old.model_dump(mode="json"),
            "trace": trace.model_dump(mode="json"),
            "recording": recording.model_dump(mode="json"),
            "handoff": CoverageMethodHandoff(
                snapshot_id=saved.request.id,
                snapshot_fingerprint=saved.fingerprint,
                predecessor_configuration_fingerprint=old.fingerprint,
                predecessor_posting_configuration_fingerprint=old.recording.fingerprint,
                predecessor_timing_fingerprint=old.recording.timing_fingerprint,
                prefix_start_at=request.query.start_at,
                cutover=cutover,
                ledger=saved.window.ledger,
            ).model_dump(mode="json"),
        }
    )
    query = request.query.model_copy(
        update={"end_at": request.query.end_at + timedelta(seconds=15)}
    )
    gpu = config.gpu_uuids[0]
    cells = (
        WindowCoverageCell(
            gpu_uuid=gpu,
            start_at=query.start_at,
            end_at=cutover.compute_observed_at,
            state="uncovered",
            reason="BEFORE_RECORDING_START",
        ),
        WindowCoverageCell(
            gpu_uuid=gpu,
            start_at=cutover.compute_observed_at,
            end_at=query.end_at,
            state="observed_idle",
            reason="SAMPLED_IDLE",
        ),
    )
    return saved, config, query, cells


def apply(windows, saved, config, query, cells):
    with windows.service.sessions() as db:
        result = apply_method_handoff(
            db,
            config,
            query,
            cells,
            saved.window.ledger,
            windows.service._now(),
            sessions=windows.service.sessions,
        )
        db.rollback()
    return result


def test_directly_captured_handoff_has_no_working_build_to_retire(windows):
    from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext
    from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
    from aris.modules.lyra.handoff_proof_maintenance import HandoffProofMaintenance

    saved, config, _, _ = setup_handoff(windows)
    end = saved.window.query.end_at
    cutoff = (end + timedelta(days=7 - end.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    maintenance = CompletedBuildMaintenance(
        windows.service.sessions, clock=lambda: cutoff + timedelta(days=1)
    )
    assert (
        HandoffProofMaintenance(maintenance).step(
            BuildProofMaintenanceContext(request_id="fixture-manual-handoff"),
            config,
            before=cutoff,
            timezone="UTC",
        )
        is None
    )
    assert windows.service.exact(saved.request.id) == saved


def test_saved_predecessor_carries_exact_old_time_and_keeps_new_suffix(windows):
    saved, config, query, cells = setup_handoff(windows)
    combined = apply(windows, saved, config, query, cells)
    assert combined[:-1] == saved.window.cells
    assert combined[-1] == cells[-1]
    assert sum(c.microseconds for c in combined if c.state == "recorded") == 30_000_000
    assert sum(c.microseconds for c in combined) == 45_000_000
    assert windows.service.exact(saved.request.id) == saved
    clipped = query.model_copy(update={"start_at": query.start_at + timedelta(seconds=5)})
    subset = apply(windows, saved, config, clipped, cells)
    assert subset[0].start_at == clipped.start_at
    assert sum(c.microseconds for c in subset if c.state == "recorded") == 25_000_000


def test_handoff_rejects_wrong_prefix_and_changed_source(windows):
    saved, config, query, cells = setup_handoff(windows)
    for change in (
        {"snapshot_fingerprint": "0" * 64},
        {"cutover": config.handoff.cutover.model_copy(update={"fingerprint": "0" * 64})},
    ):
        changed = config.model_copy(update={"handoff": config.handoff.model_copy(update=change)})
        with pytest.raises(DomainError) as error:
            apply(windows, saved, changed, query, cells)
        assert error.value.code == "CONFLICT"
    with pytest.raises(DomainError, match="precedes"):
        apply(
            windows,
            saved,
            config,
            query.model_copy(
                update={
                    "start_at": query.start_at - timedelta(seconds=1),
                }
            ),
            cells,
        )


def test_handoff_cannot_overlay_before_an_old_claim_has_ended(windows):
    saved, config, query, cells = setup_handoff(windows, earlier=True)
    with pytest.raises(DomainError, match="extends beyond"):
        apply(windows, saved, config, query, cells)


def test_later_fragment_does_not_reopen_predecessor_or_raw_source(windows, monkeypatch):
    saved, config, query, cells = setup_handoff(windows)
    query = query.model_copy(update={"start_at": config.handoff.cutover.compute_observed_at})

    def forbidden(*args, **kwargs):
        raise AssertionError("A later fragment reread the preserved old prefix")

    monkeypatch.setattr("aris.modules.lyra.method_handoff.UsageWindowRepository.get", forbidden)
    assert apply(windows, saved, config, query, cells[1:]) == cells[1:]


@pytest.mark.parametrize("path", ["fragment", "window"])
def test_new_source_captures_mixed_prefix_and_idle_suffix_without_reposting(windows, path):
    saved, config, query, _ = setup_handoff(windows)
    config = config.model_copy(update={"method": "indexed_sampled_residency_edges"})
    original = windows.service
    trace = UsageTraceConsumerService(
        original.sessions,
        original.coverage.archive,
        VegaUsageObservations(original.sessions),
        configuration=config.trace,
        clock=original.clock,
    )
    receipt = trace.consume(
        CONTEXT,
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=config.trace.fingerprint,
            expected_revision=0,
            through_seq=saved.window.source.highest_committed_seq,
        ),
    )
    record = trace.exact(receipt.id)
    attestations = TraceAttestationService(original.sessions, trace, clock=original.clock)
    proof = attest(attestations, trace, record)
    coverage_service = ProcessingCoverageService(
        original.sessions,
        attestations,
        original.coverage.archive,
        original.identities,
        configuration=config,
        clock=original.clock,
    )
    request = capture_request(coverage_service, proof, query.start_at, query.end_at)
    if path == "fragment":
        fragments = CoverageFragmentService(coverage_service)
        result = fragments.record(CONTEXT, request).stored.fragment
        assert fragments.record(CONTEXT, request).duplicate
        assert result.identity_revision is not None
        assert result.recorded_microseconds == 30_000_000
        assert result.locally_complete
    else:
        manifest = coverage_service.record(CONTEXT, request).manifest
        snapshots = UsageWindowSnapshotService(
            original.sessions,
            coverage_service,
            original.archive,
            original.identities,
            configuration=config,
            clock=original.clock,
        )
        captured = snapshots.capture(
            CONTEXT,
            CaptureUsageWindow(
                id=uuid4(),
                query=query,
                expected_configuration_fingerprint=config.fingerprint,
                expected_source_fingerprint=saved.window.source.fingerprint,
                ledger=saved.window.ledger,
                manifests=(
                    WindowManifestSelection(
                        id=manifest.analysis.request.id, fingerprint=manifest.fingerprint
                    ),
                ),
            ),
        ).snapshot
        result = captured.window
        assert result.verified_usage_microseconds == result.total_usage_microseconds == 30_000_000
        assert snapshots.reverify(captured.request.id) == captured
    assert sum(c.microseconds for c in result.cells) == 45_000_000
    assert result.cells[-1].state == "observed_idle"
    assert original.exact(saved.request.id) == saved
