from datetime import timedelta

import pytest
from sqlalchemy import func, select

from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_schemas import CoverageMethodHandoff
from aris.modules.lyra.handoff_proof_maintenance import HandoffProofMaintenance
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.vega.models import AgentMessage
from tests.test_completed_build_retirement import (
    CONTEXT,
    acceptance,
    admin_state,
    derivations,
    drain,
    history_state,
    ledger,
    partition_recording,
    setup,
    stable_recording,
)
from tests.test_stable_coverage import post_remaining

__all__ = [
    "acceptance",
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_recording",
]


def handoff_build(stable):
    build, plan, maintenance, cutoff = setup(stable)
    saved = drain(build, plan).snapshot
    with build.sessions() as db:
        steps = CoverageBuildRepository(db).completed_steps(plan)
    cutover = next(
        point
        for step in steps
        for point in build.coverage.exact(step.manifest.id).analysis.observations
        if point.compute_observed_at == plan.request.query.end_at
    )
    old = plan.configuration
    rule = old.trace.continuity.model_copy(update={"owner_accounting": "independent_users"})
    trace = old.trace.model_copy(
        update={
            "continuity": rule,
            "consumer_id": "handoff",
            "source_ref": "handoff",
            "initial_after_seq": cutover.seq - 1,
        }
    )
    recording = old.recording.model_copy(
        update={
            "source_ref": "handoff",
            "recording_start_at": cutover.compute_observed_at,
            "timing_fingerprint": residency_fingerprint(rule, trace.formation),
        }
    )
    configuration = type(old).model_validate(
        {
            **old.model_dump(),
            "trace": trace,
            "recording": recording,
            "handoff": CoverageMethodHandoff(
                snapshot_id=saved.request.id,
                snapshot_fingerprint=saved.fingerprint,
                predecessor_configuration_fingerprint=old.fingerprint,
                predecessor_posting_configuration_fingerprint=old.recording.fingerprint,
                predecessor_timing_fingerprint=old.recording.timing_fingerprint,
                prefix_start_at=plan.request.query.start_at,
                cutover=cutover,
                ledger=saved.window.ledger,
            ),
        }
    )
    return build, plan, maintenance, cutoff, saved, configuration


def test_completed_handoff_retires_only_working_proofs_and_resumes_after_restart(
    stable_recording, monkeypatch
):
    build, plan, maintenance, cutoff, saved, configuration = handoff_build(stable_recording)
    with build.sessions() as db:
        raw = db.scalar(select(func.count()).select_from(AgentMessage))
        head = UsageLedgerRepository(db).head(configuration.trace.node_id)
    service = HandoffProofMaintenance(maintenance)
    first = service.step(CONTEXT, configuration, before=cutoff, timezone="UTC")
    assert first.action == "sealed_handoff_build"

    def no_full_window(*args):
        raise AssertionError("Sealed proof steps must not reload the original interval body")

    retired = 0
    with monkeypatch.context() as patch:
        patch.setattr(UsageWindowRepository, "get", no_full_window)
        for _ in range(34):
            # Rebuilding the service models a worker restart between commits.
            progress = HandoffProofMaintenance(maintenance).step(
                CONTEXT, configuration, before=cutoff, timezone="UTC"
            )
            if progress is None:
                break
            assert progress.action == "retired_handoff_proofs" and progress.retired_steps <= 128
            retired += progress.retired_steps
        else:
            pytest.fail("Finite handoff build did not finish")
    assert retired == plan.target_revision - plan.start_revision
    with build.sessions() as db:
        assert UsageWindowRepository(db).get(saved.request.id) == saved
        assert db.scalar(select(func.count()).select_from(AgentMessage)) == raw
        assert UsageLedgerRepository(db).head(configuration.trace.node_id) == head
        assert BuildSealRepository(db).remaining_revisions(plan.request.id) == ()


@pytest.mark.parametrize("changed", ["open_week", "fingerprint", "ledger"])
def test_handoff_proofs_refuse_unclosed_or_changed_sources(stable_recording, changed):
    build, plan, maintenance, cutoff, saved, configuration = handoff_build(stable_recording)
    if changed == "open_week":
        cutoff = maintenance.clock() + timedelta(days=7)
    elif changed == "fingerprint":
        configuration = configuration.model_copy(
            update={
                "handoff": configuration.handoff.model_copy(
                    update={"snapshot_fingerprint": "f" * 64}
                )
            }
        )
    else:
        writer, closed, _ = stable_recording
        post_remaining(writer, closed)
    with pytest.raises(DomainError):
        HandoffProofMaintenance(maintenance).step(
            CONTEXT, configuration, before=cutoff, timezone="UTC"
        )
    with build.sessions() as db:
        assert BuildSealRepository(db).get(plan.request.id) is None
        assert UsageWindowRepository(db).get(saved.request.id) == saved
