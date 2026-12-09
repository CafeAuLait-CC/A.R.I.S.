from datetime import timedelta
from time import monotonic

import pytest

from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.lyra.recording_job_schemas import RecordingWorkSelection
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.stable_dispatch_repo import StableDispatchRepository
from aris.modules.lyra.stable_dispatch_service import StableWindowDispatcher
from aris.modules.lyra.stable_pipeline_service import StableRecordingPipelineService
from aris.modules.lyra.stable_window_plan_schemas import stable_plan_fingerprint
from aris.modules.lyra.terminal_layouts import terminal_insufficient_layout
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from tests.test_stable_dispatch import (
    admin_state,
    derivations,
    history_state,
    ledger,
    partition_recording,
    stable_dispatch,
    stable_pipeline,
)
from tests.test_stable_pipeline import incoming, sizes
from tests.test_usage_ledger import POST

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_dispatch",
    "stable_pipeline",
]


def closed_plan(pipeline, *, after=18, name=None):
    config = pipeline.configuration
    trace_config = config.trace.model_copy(
        update={"consumer_id": name or f"terminal-layout-{after}", "initial_after_seq": after}
    )
    trace = UsageTraceConsumerService(
        pipeline.sessions,
        pipeline.trace.archive,
        pipeline.trace.observations,
        configuration=trace_config,
        clock=pipeline.clock,
    )
    other = StableRecordingPipelineService(
        pipeline.sessions,
        trace,
        pipeline.attestations,
        pipeline.segments,
        pipeline.plans,
        configuration=config.model_copy(update={"trace": trace_config}),
        clock=pipeline.clock,
    )
    batch = other.consume(POST, incoming(other)).batch
    plan = pipeline.plans.progress(batch.outcomes[0].layout_key)
    assert plan.witness.state_at_record == "closed"
    selection = RecordingWorkSelection(
        recording_configuration_fingerprint=config.recording.fingerprint,
        partition_method_fingerprint=config.method.fingerprint,
        stable_method_fingerprint=config.method.fingerprint,
        include_closed_runs=False,
    )
    return plan, StableWindowDispatcher(pipeline.plans), selection


def requirement(pipeline, plan):
    point = plan.witness.parent_run.first
    with pipeline.sessions() as db:
        return recording_source_requirements_in_transaction(
            db,
            UsageArchiveHeadQuery(agent_id=point.agent_id, node_id=point.node_id),
            deadline=monotonic() + 10,
        )


def blockage(pipeline, plan):
    with pipeline.sessions() as db:
        repo = StableDispatchRepository(db)
        attempt = repo.get(plan.key)
        return attempt, repo.events((attempt,))[str(attempt.event_id)]


def changed_event(event, **changes):
    values = {column.name: getattr(event, column.name) for column in DomainEvent.__table__.c}
    return DomainEvent(**{**values, **changes})


def test_terminal_parent_releases_only_its_source_pin_and_preserves_real_work(stable_pipeline):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    assert plan.witness.parent_run.observed_microseconds == 15_000_000
    assert requirement(pipeline, plan).earliest_required_seq == 19
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, event = blockage(pipeline, plan)
    assert terminal_insufficient_layout(plan, attempt, event)
    before = sizes(pipeline)
    assert requirement(pipeline, plan).earliest_required_seq is None
    assert sizes(pipeline) == before
    assert pipeline.plans.progress(plan.key) == plan
    assert dispatcher.status(plan.key) == attempt

    # A separately qualified pending acceptance/job remains a genuine source user.
    qualified, _, _ = closed_plan(pipeline, after=16)
    dispatched = dispatcher.dispatch_next(POST, selection)
    assert dispatched.state == "enqueued" and dispatched.dispatch.plan.key == qualified.key
    assert requirement(pipeline, plan).earliest_required_seq == 17
    claim = pipeline.plans.jobs.claim(POST, selection=selection)
    assert pipeline.plans.jobs.execute(POST, claim).state == "completed"
    assert requirement(pipeline, plan).earliest_required_seq is None
    assert pipeline.plans.progress(plan.key) == plan
    assert dispatcher.status(plan.key) == attempt


def test_terminal_proof_rejects_missing_stale_changed_or_nonterminal_evidence(stable_pipeline):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, event = blockage(pipeline, plan)
    newer = plan.model_copy(update={"version": plan.version + 1})
    newer = newer.model_copy(update={"fingerprint": stable_plan_fingerprint(newer)})
    cases = (
        (plan, None, event),
        (plan, attempt, None),
        (newer, attempt, event),
        (plan.model_copy(update={"fingerprint": "0" * 64}), attempt, event),
        (plan, attempt.model_copy(update={"blocked": False}), event),
        (plan, attempt.model_copy(update={"last_error_code": "RETRYABLE_DATABASE_ERROR"}), event),
        (plan, attempt.model_copy(update={"observed_plan_version": plan.version + 1}), event),
        (plan, attempt, changed_event(event, event_type="lyra.usage.stable_dispatch.retry")),
        (plan, attempt, changed_event(event, event_version=2)),
        (plan, attempt, changed_event(event, actor="another-producer")),
        (plan, attempt, changed_event(event, aggregate_id="0" * 64)),
        (plan, attempt, changed_event(event, aggregate_version=attempt.version + 1)),
        (plan, attempt, changed_event(event, causation_id=str(attempt.event_id))),
        (
            plan,
            attempt,
            changed_event(event, recorded_at=attempt.updated_at + timedelta(seconds=1)),
        ),
        (
            plan,
            attempt,
            changed_event(event, payload={**event.payload, "quota_usage_available": 0}),
        ),
    )
    for index, values in enumerate(cases):
        assert not terminal_insufficient_layout(*values), index


def test_exact_formation_boundary_with_identity_review_still_requires_source(
    stable_pipeline, monkeypatch
):
    pipeline = stable_pipeline[0]
    plan, dispatcher, selection = closed_plan(pipeline, after=16)
    assert plan.witness.parent_run.intervals == 2
    assert plan.witness.parent_run.observed_microseconds == 30_000_000

    def identity_unavailable(*args):
        raise DomainError("USAGE_NEEDS_REVIEW", "fixture identity is unresolved", 409)

    monkeypatch.setattr(pipeline.plans, "dispatch_in_transaction", identity_unavailable)
    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    attempt, event = blockage(pipeline, plan)
    assert not terminal_insufficient_layout(plan, attempt, event)
    assert requirement(pipeline, plan).earliest_required_seq == 17


def test_insufficient_first_tail_cannot_hide_another_qualified_remaining_window(stable_dispatch):
    dispatcher, selection, pipeline, _, _ = stable_dispatch
    method = StableResidencyLayoutMethod(max_intervals=2)
    pipeline.plans.evidence.method = method
    pipeline.configuration = pipeline.configuration.model_copy(update={"method": method})
    closed = pipeline.consume(POST, incoming(pipeline)).batch
    key = closed.outcomes[0].layout_key
    selection = selection.model_copy(update={"stable_method_fingerprint": method.fingerprint})
    assert dispatcher.dispatch_next(POST, selection, limit=8).state == "enqueued"
    assert dispatcher.dispatch_next(POST, selection, limit=8).state == "blocked"
    plan = pipeline.plans.progress(key)
    attempt, event = blockage(pipeline, plan)
    assert plan.page.total_planned_windows - plan.next_window == 2
    assert not terminal_insufficient_layout(plan, attempt, event)
    assert requirement(pipeline, plan).earliest_required_seq == 3


def test_terminal_dispatch_metadata_batches_keep_the_existing_inventory_budget(stable_pipeline):
    pipeline = stable_pipeline[0]
    with pipeline.sessions() as db:
        repo = StableDispatchRepository(db)
        assert repo.get_many(()) == {} and repo.events(()) == {}
        with pytest.raises(ValueError):
            repo.get_many(tuple(f"{index:064x}" for index in range(65)))
