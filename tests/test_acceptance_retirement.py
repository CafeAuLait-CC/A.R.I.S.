"""Old compact successes survive accepted-proof expiry without new measurements."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.modules.lyra.acceptance_retirement_models import AcceptanceRetirementRow
from aris.modules.lyra.acceptance_retirement_repo import AcceptanceRetirementRepository
from aris.modules.lyra.acceptance_retirement_schemas import AcceptanceRetirement
from aris.modules.lyra.acceptance_retirement_service import AcceptanceArtifactMaintenance
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.models import StableWindowAcceptanceRow, UsageLedgerEntryRow
from aris.modules.lyra.retention_capture_service import protect_pending_recording_in_transaction
from aris.modules.lyra.stable_window_acceptance_repo import StableWindowAcceptanceRepository
from aris.modules.lyra.stable_window_recording_repo import StableWindowRecordingRepository
from tests.test_derivation_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared,
    source_weekly_recording,
    verified_week,
)
from tests.test_usage_ledger import POST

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


def ready(state):
    schedules, definition, incoming, graph, clock, derivations = prepared(state)
    service = AcceptanceArtifactMaintenance(
        schedules.sessions, tuple(derivations.plans.values()), enabled=True, clock=schedules.clock
    )
    assert service.discover() == 0  # Parent completion is an explicit dependency.
    assert derivations.discover() == 1
    for _ in range(8):
        if derivations.run_once()["state"] == "completed":
            break
    else:
        pytest.fail("Fixture derivation maintenance did not complete")
    return schedules, definition, incoming, graph, clock, service


def test_expired_acceptance_replays_original_recording_and_completed_job(
    verified_week, monkeypatch
):
    schedules, definition, incoming, graph, _, service = ready(verified_week)
    recorder, jobs = graph.pump.jobs.stable_recorder, graph.pump.jobs
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    with schedules.sessions() as db:
        caps = DerivationRetirementRepository(db).get_many(
            tuple(UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id)))
        )
        originals = StableWindowAcceptanceRepository(db).get_many(
            tuple(cap.recording.request.key for cap in caps.values())
        )
        before = tuple(
            db.scalars(select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id))
        )
        keys = set(db.scalars(select(StableWindowAcceptanceRow.key)))
        old_jobs = {cap.recording.id: jobs.exact(cap.recording.id) for cap in caps.values()}
        cap = next(iter(caps.values()))
        original = originals[cap.recording.request.key]
    assert not AcceptanceArtifactMaintenance(
        service.sessions, tuple(service.plans.values())
    ).discover()
    assert service.discover() == 1 and service.discover() == 0
    # A plausible-looking link cannot replace another layout's original body.
    fields = dict(
        key=cap.recording.request.key,
        layout_key="f" * 64,
        work_id=cap.work_id,
        derivation_id=cap.provenance.id,
        derivation_retirement_id=cap.id,
        derivation_retirement_fingerprint=cap.fingerprint,
        retired_at=service._now(),
        original_canonical_bytes=len(original.model_dump_json().encode()),
    )
    draft = AcceptanceRetirement.model_construct(**fields, fingerprint="0" * 64)
    forged = AcceptanceRetirement(**fields, fingerprint=draft.content_fingerprint())
    with pytest.raises(DBAPIError, match="source differs"), schedules.sessions.begin() as db:
        AcceptanceRetirementRepository(db).append_many((forged,))
    assert service.run_once()["retired"] == len(caps)
    assert service.run_once()["state"] == "completed"
    assert service.next_due_at() is None and service.run_once()["state"] == "idle"
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AcceptanceRetirementRow)) == len(caps)
        for cap in caps.values():
            pair = AcceptanceRetirementRepository(db).get(cap.recording.request.key)
            assert pair[1] == cap
            replay = StableWindowRecordingRepository().get(db, cap.recording.request)
            assert (
                replay.duplicate and replay.model_copy(update={"duplicate": False}) == cap.recording
            )
            with pytest.raises(DomainError) as expired:
                StableWindowAcceptanceRepository(db).get(cap.recording.request.key)
            assert (expired.value.status, expired.value.code) == (410, "USAGE_DETAIL_EXPIRED")
            with pytest.raises(DomainError) as expired:
                StableWindowRecordingRepository().evidence_for_operation(db, cap.recording.id)
            assert expired.value.status == 410
        assert (
            tuple(
                db.scalars(
                    select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id)
                )
            )
            == before
        )
        for key in keys - set(originals):
            assert StableWindowAcceptanceRepository(db).get(key) is not None
    for cap in caps.values():
        assert (
            recorder.record(POST, cap.recording.request).model_copy(update={"duplicate": False})
            == cap.recording
        )
        assert jobs.exact(cap.recording.id) == old_jobs[cap.recording.id]
        duplicate = jobs.enqueue(POST, old_jobs[cap.recording.id].request)
        assert duplicate.duplicate and duplicate.job == old_jobs[cap.recording.id]
        with pytest.raises(DomainError) as mismatch:
            recorder.record(
                POST,
                cap.recording.request.model_copy(
                    update={"expected_acceptance_fingerprint": "f" * 64}
                ),
            )
        assert mismatch.value.status == 409
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    with monkeypatch.context() as patch:
        patch.setattr(AcceptanceRetirementRepository, "get", lambda *args: None)
        with pytest.raises(DomainError) as broken:
            recorder.acceptances.exact(cap.recording.request.key)
        assert broken.value.status == 503  # Missing provenance cannot be called normal expiry.
    for sql in (
        "UPDATE usage_stable_window_acceptances SET canonical_record=canonical_record",
        "DELETE FROM usage_stable_window_acceptances",
        "UPDATE usage_acceptance_retirements SET fingerprint=fingerprint",
        "DELETE FROM usage_acceptance_retirements",
        "UPDATE usage_acceptance_retirement_work SET retired_count=0",
    ):
        with pytest.raises(DBAPIError, match="immutable"), schedules.sessions.begin() as db:
            db.execute(text(sql))


def test_acceptance_batch_failure_is_atomic_and_retries_only_until_its_deadlines(verified_week):
    schedules, _, _, _, clock, service = ready(verified_week)
    assert service.discover() == 1
    engine = schedules.sessions.kw["bind"]

    def interrupt(connection, cursor, statement, *args):
        if statement.lower().startswith("insert into audit_logs"):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture audit unavailable", 503)

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        for seconds, expected in ((0, "waiting"), (60, "waiting"), (120, "failed")):
            clock["now"] += timedelta(seconds=seconds)
            result = service.run_once()
            assert result["state"] == expected and not result["retired"]
            assert service.run_once()["state"] == "idle"
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    with schedules.sessions() as db:
        assert not db.scalar(select(func.count()).select_from(AcceptanceRetirementRow))
    assert service.next_due_at() is None and service.failed_count() == 1
    progress = service.recent()[0]
    service.retry(UUID(progress["work_id"]), datetime.fromisoformat(progress["updated_at"]))
    assert service.run_once()["retired"] > 0


def test_postgresql_acceptance_expiry_serializes_original_replay_without_raw_gate(verified_week):
    if verified_week[0].sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL row and advisory locks")
    schedules, _, _, graph, _, service = ready(verified_week)
    service.discover()
    with schedules.sessions() as db:
        cap = DerivationRetirementRepository(db).get(
            UUID(db.scalar(select(DerivationRetirementRow.derivation_id).limit(1)))
        )
    engine, entered, release = schedules.sessions.kw["bind"], Event(), Event()

    def pause(connection, cursor, statement, *args):
        if (
            statement.lower().startswith("insert into usage_acceptance_retirements")
            and not entered.is_set()
        ):
            entered.set()
            assert release.wait(5)

    event.listen(engine, "before_cursor_execute", pause)
    try:
        with schedules.sessions.begin() as registering, ThreadPoolExecutor(max_workers=3) as pool:
            protect_pending_recording_in_transaction(registering)
            first = pool.submit(service.run_once)
            try:
                assert entered.wait(5), first.result(timeout=1)
                assert pool.submit(service.run_once).result(timeout=3)["state"] == "idle"
                replay = pool.submit(
                    graph.pump.jobs.stable_recorder.record, POST, cap.recording.request
                )
            finally:
                release.set()
            assert first.result(timeout=5)["retired"] > 0
            assert replay.result(timeout=5).model_copy(update={"duplicate": False}) == cap.recording
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", pause)
    assert service.run_once()["state"] == "completed"
