"""Only real source progress schedules another bounded attempt; disposal stays separate."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.followup_wakeup_repo import FollowupWakeupRepository
from aris.modules.lyra.pipeline_retirement_models import PipelineRetirementWorkRow
from aris.modules.lyra.pipeline_retirement_service import PipelineBatchRowMaintenance
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from tests.test_trace_capsule_retirement import (
    admin_state,
    closed_capsules,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]


@pytest.mark.parametrize("partition_recording", [34], indirect=True)
@pytest.mark.parametrize("source_weekly_recording", [{"receipt_seconds": 700}], indirect=True)
@pytest.mark.parametrize(
    "on_time_weekly_recording",
    [{"source_limit": 8, "pump_ticks": 64, "advance_clock": True}],
    indirect=True,
)
@pytest.mark.parametrize("verified_week", [{"seed_received_seconds": 700}], indirect=True)
def test_pipeline_follows_new_committed_capsules_without_waiting_for_next_week(
    verified_week,
    monkeypatch,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
):
    schedules, _, _, _, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    # Restrict only this first real batch's size; all original source gates and
    # writers still run, leaving genuine upstream work for a later commit.
    original_candidates = TraceCapsuleRepository.candidates
    with monkeypatch.context() as patch:
        patch.setattr(
            TraceCapsuleRepository,
            "candidates",
            lambda self, *args: original_candidates(self, *args)[:1],
        )
        for _ in range(34):
            first = capsules.run_once()
            if first["retired"]:
                break
    assert first["retired"] == 1, first
    pipeline = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
    assert pipeline.discover() == 1
    for _ in range(4):
        result = pipeline.run_once()
        if result["state"] == "waiting":
            break
    assert result["state"] == "waiting"
    with schedules.sessions() as db:
        before = db.scalar(select(PipelineRetirementWorkRow))
        stamp = utc(before.updated_at)
        due = utc(before.available_at)
        saved = (before.after_revision, before.failures, before.retired_count, before.removed_bytes)
        id = UUID(before.work_id)
    now = schedules.clock() + timedelta(seconds=1)
    assert now < due
    monkeypatch.setattr(capsules.traces, "clock", lambda: now)
    assert capsules.run_once()["retired"] > 0

    def interrupt_commit(db):
        raise RuntimeError("synthetic scheduling commit interruption")

    with monkeypatch.context() as patch:
        patch.setattr(
            "aris.modules.lyra.pipeline_retirement_service.commit_owned_transaction",
            interrupt_commit,
        )
        with pytest.raises(RuntimeError, match="scheduling commit interruption"):
            pipeline.discover()
    with schedules.sessions() as db:
        row = db.get(PipelineRetirementWorkRow, str(id))
        assert row.state == "waiting" and utc(row.updated_at) == stamp
        assert utc(row.available_at) == due
        assert not db.scalar(
            select(AuditEntry.id).where(
                AuditEntry.action == "lyra.pipeline_batch.dependency_recheck_scheduled"
            )
        )
    if schedules.sessions.kw["bind"].dialect.name == "postgresql":

        def resume_one():
            owner = PipelineBatchRowMaintenance(schedules.sessions, capsules, enabled=True)
            assert owner.discover() == 0
            return owner.resumed_count

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: resume_one(), range(2))) == [0, 1]
    else:
        assert pipeline.discover() == 0 and pipeline.resumed_count == 1
    with schedules.sessions() as db:
        row = db.get(PipelineRetirementWorkRow, str(id))
        assert row.state == "ready" and utc(row.available_at) == now
        assert (row.after_revision, row.failures, row.retired_count, row.removed_bytes) == saved
        audit = db.scalar(
            select(AuditEntry).where(
                AuditEntry.action == "lyra.pipeline_batch.dependency_recheck_scheduled"
            )
        )
        assert audit.changes["previous_updated_at"] == stamp.isoformat()
        assert audit.changes["failures_preserved"] == saved[1]
    assert pipeline.discover() == 0 and pipeline.resumed_count == 0
    assert pipeline.run_once()["retired"] > 0


def test_unadvanced_boundary_and_false_hint_never_resume_waiting_or_disabled_work(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, _, _, _, capsules = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    assert capsules.discover() == 1
    for _ in range(8):
        result = capsules.run_once()
        if result["state"] in {"waiting", "completed"}:
            break
    assert result["state"] == "waiting"
    with schedules.sessions() as db:
        row = db.scalar(select(TraceCapsuleWorkRow))
        id = UUID(row.work_id)
        before = {c.name: getattr(row, c.name) for c in row.__table__.c}
        assert (
            FollowupWakeupRepository(db).capsules_after_boundary(
                tuple(capsules.plans), capsules.traces._now()
            )
            == ()
        )
        assert (
            FollowupWakeupRepository(db).capsules_after_boundary((uuid4(),), capsules.traces._now())
            == ()
        )
    assert capsules.discover() == 0 and capsules.resumed_count == 0
    with monkeypatch.context() as patch:
        # An inventory hint alone is not an authoritative boundary advancement.
        patch.setattr(FollowupWakeupRepository, "capsules_after_boundary", lambda *a: (id,))
        assert capsules.discover() == 0 and capsules.resumed_count == 0
    with schedules.sessions() as db:
        row = db.get(TraceCapsuleWorkRow, str(id))
        assert {c.name: getattr(row, c.name) for c in row.__table__.c} == before
        assert not db.scalar(
            select(AuditEntry.id).where(
                AuditEntry.action == "lyra.trace_capsule.dependency_recheck_scheduled"
            )
        )
    disabled = type(capsules)(schedules.sessions, capsules.traces, enabled=False)
    assert disabled.discover() == 0 and disabled.resumed_count == 0
    # Failed work must remain stopped even if a scheduling inventory returns
    # its ID; exhaust it through the original owner, without fabricating state.
    now = [utc(before["available_at"])]
    monkeypatch.setattr(capsules.traces, "clock", lambda: now[0])

    def unavailable(*args, **kwargs):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "synthetic proof outage", 503)

    with monkeypatch.context() as patch:
        patch.setattr(capsules, "_proof", unavailable)
        for i in range(3):
            now[0] += timedelta(seconds=31)
            assert capsules.run_once()["state"] == ("failed" if i == 2 else "waiting")
    with monkeypatch.context() as patch:
        patch.setattr(FollowupWakeupRepository, "capsules_after_boundary", lambda *a: (id,))
        assert capsules.discover() == 0 and capsules.resumed_count == 0
    with schedules.sessions() as db:
        row = db.get(TraceCapsuleWorkRow, str(id))
        assert row.state == "failed" and row.failures == 3 and row.available_at is None
