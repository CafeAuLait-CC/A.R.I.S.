"""Bound raw replay by a recorded, still independently reproducible stable window."""

from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.residency_layout import plan_residency_windows
from aris.modules.lyra.residency_state import ResidencyRun
from aris.modules.lyra.stable_window_plan_repo import StableWindowPlanRepository
from aris.modules.lyra.stable_window_recording_repo import StableWindowRecordingRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConfiguration


def stable_replay_floor(db: Session, config: UsageTraceConfiguration, run: ResidencyRun) -> int:
    """Pending jobs, older checkpoints and the trace anchor impose separate limits."""
    first = run.first.seq
    repo = StableWindowPlanRepository(db)
    plan = repo.for_run(config.node_id, config.consumer_id, run.id)
    if plan is None or not plan.witness.request.after_interval:
        return first
    witness = plan.witness
    if (
        witness.request.expected_trace_configuration_fingerprint != config.fingerprint
        or witness.parent_run.first != run.first
        or witness.parent_run.id != run.id
        or witness.consumer_id != config.consumer_id
    ):
        raise DomainError("CONFLICT", "Rolling residency source differs", 409)
    index = witness.request.after_interval // plan.method.max_intervals
    window = plan_residency_windows(witness, plan.method, first_window=index, limit=1).windows[0]
    operation = repo.recorded_operation(window.key)
    if operation is None:
        return first
    try:
        evidence = StableWindowRecordingRepository().evidence_for_operation(db, UUID(operation))
    except DomainError as error:
        if error.code == "USAGE_DETAIL_EXPIRED":
            return first
        raise
    if evidence is None:
        return first
    accepted = evidence.acceptance
    original = accepted.proof.original
    if (
        accepted.configuration != plan.configuration
        or accepted.proof.layout_key != plan.key
        or accepted.proof.window.key != window.key
        or accepted.proof.window.kind != "stable_prefix"
        or accepted.proof.window.index != index
        or original.parent_run.first != run.first
        or original.candidate.evidence[0] != witness.candidate.evidence[0]
        or original.verified_first_seq != witness.verified_first_seq
    ):
        raise DomainError("CONFLICT", "Rolling residency proof differs from its posting", 409)
    # A historical checkpoint may precede the live plan. Keep its own edge.
    return min(run.last.seq, witness.verified_first_seq)
