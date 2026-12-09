from time import monotonic
from uuid import UUID

import pytest
from sqlalchemy import event

from aris.core.contracts import DomainError
from aris.modules.lyra import retention_work_service
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.stable_window_plan_repo import StableWindowPlanRepository
from aris.modules.lyra.stable_window_plan_schemas import StableWindowDispatchRequest
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from tests.test_terminal_layouts import (
    admin_state,
    closed_plan,
    derivations,
    history_state,
    ledger,
    partition_recording,
    requirement,
    stable_pipeline,
)
from tests.test_usage_ledger import POST

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_pipeline",
]


def test_sixty_five_original_layouts_require_positive_proof_and_bounded_body_batches(
    stable_pipeline, monkeypatch
):
    pipeline = stable_pipeline[0]
    plans = []
    for index in range(65):
        plan, dispatcher, selection = closed_plan(pipeline, name=f"terminal-inventory-{index}")
        plans.append(plan)
    with pipeline.sessions() as db:
        repo = RetentionRepository(db)
        assert len(repo.pending_work_ids(64)[2]) == 64
        assert len(repo.pending_work_ids(64, stable_limit=513)[2]) == 65
    with pytest.raises(DomainError) as error:
        requirement(pipeline, plans[0])
    assert error.value.code == "DEPENDENCY_UNAVAILABLE"  # 65 genuinely unresolved plans.

    assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    assert requirement(pipeline, plans[0]).earliest_required_seq == 19  # Still 64 real plans.
    for _ in range(64):
        assert dispatcher.dispatch_next(POST, selection).state == "blocked"
    assert dispatcher.dispatch_next(POST, selection).state == "idle"

    total_bytes = sum(len(canonical_trace(plan).encode()) for plan in plans)
    with monkeypatch.context() as patch:
        patch.setattr(retention_work_service, "MAX_REVIEWED_STABLE_BYTES", total_bytes - 1)
        with pytest.raises(DomainError) as error:
            requirement(pipeline, plans[0])
        assert error.value.code == "DEPENDENCY_UNAVAILABLE"
        assert "byte budget" in error.value.message
    result = requirement(pipeline, plans[0])
    assert result.inspected_stable_plans == 65 and result.earliest_required_seq is None
    assert all(pipeline.plans.progress(plan.key) == plan for plan in plans)


def test_candidate_real_work_deadline_and_reader_limits_fail_closed(stable_pipeline, monkeypatch):
    pipeline = stable_pipeline[0]
    plan, _, _ = closed_plan(pipeline)
    with pipeline.sessions() as db:
        repo = RetentionRepository(db)
        for limit in (0, 514, True):
            with pytest.raises(ValueError):
                repo.pending_work_ids(65, stable_limit=limit)
        with pytest.raises(DomainError) as error:
            StableWindowPlanRepository(db).get_many((plan.key,), max_bytes=0)
        assert error.value.code == "DEPENDENCY_UNAVAILABLE"
    with pipeline.sessions() as db, pytest.raises(DomainError) as error:
        recording_source_requirements_in_transaction(
            db,
            UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a"),
            deadline=monotonic() - 1,
        )
    assert error.value.code == "RETRYABLE_DATABASE_ERROR"

    def inventory(stable_count, other=None):
        groups = [(), (), tuple(f"{index:064x}" for index in range(stable_count)), ()]
        if other is not None:
            groups[other] = tuple(UUID(int=index + 1) for index in range(65))
        return tuple(groups)

    with monkeypatch.context() as patch:
        patch.setattr(RetentionRepository, "pending_work_ids", lambda *args, **kw: inventory(513))
        with pytest.raises(DomainError) as error:
            requirement(pipeline, plan)
        assert error.value.code == "DEPENDENCY_UNAVAILABLE"
    # 512 is accepted for bounded inspection, then missing typed sources correctly fail.
    with monkeypatch.context() as patch:
        patch.setattr(RetentionRepository, "pending_work_ids", lambda *args, **kw: inventory(512))
        with pytest.raises(DomainError) as error:
            requirement(pipeline, plan)
        assert error.value.code == "CONFLICT"
    for kind in (0, 1, 3):
        with monkeypatch.context() as patch:
            patch.setattr(
                RetentionRepository,
                "pending_work_ids",
                lambda *args, kind=kind, **kw: inventory(0, kind),
            )
            with pytest.raises(DomainError) as error:
                requirement(pipeline, plan)
            assert error.value.code == "DEPENDENCY_UNAVAILABLE"


def test_inventory_keeps_one_atomic_union_and_plan_to_job_handoff(stable_pipeline, monkeypatch):
    pipeline = stable_pipeline[0]
    plan, _, _ = closed_plan(pipeline, after=16)
    original = RetentionRepository.pending_work_ids
    statements = []
    engine = pipeline.sessions.kw["bind"]

    def observe(connection, cursor, statement, parameters, context, executemany):
        if "UNION ALL" in statement:
            statements.append(statement)

    def after_snapshot(repo, *args, **kw):
        result = original(repo, *args, **kw)
        assert result[0] == () and result[2] == (plan.key,)
        pipeline.plans.dispatch(
            POST, StableWindowDispatchRequest(key=plan.key, expected_version=plan.version, limit=1)
        )
        return result

    monkeypatch.setattr(RetentionRepository, "pending_work_ids", after_snapshot)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        result = requirement(pipeline, plan)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert len(statements) == 1 and statements[0].count("UNION ALL") == 3
    assert result.inspected_jobs == 0 and result.earliest_required_seq == 17
    assert pipeline.plans.progress(plan.key).next_window == 1
