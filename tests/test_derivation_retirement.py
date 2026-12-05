"""Expired working evidence cannot erase, recreate or double-count original success."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.lyra import build_lyra_components
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.day_detail_schemas import DayDetailTarget
from aris.modules.lyra.derivation_provenance import capture_derivation_provenance
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.derivation_retirement_schemas import (
    DerivationRetentionPlan,
    DerivationRetirement,
)
from aris.modules.lyra.derivation_retirement_service import DerivationArtifactMaintenance
from aris.modules.lyra.derivation_schemas import UsageDerivationContext
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.models import StableRecordingLinkRow, UsageDerivation, UsageLedgerEntryRow
from aris.modules.lyra.retention_capture_service import protect_pending_recording_in_transaction
from aris.modules.lyra.stable_window_recording_repo import StableWindowRecordingRepository
from aris.modules.lyra.week_retention_work_schemas import RetentionStep
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from tests import test_partition_recording as partition_fixture
from tests import test_usage_derivations as derivation_fixture
from tests.test_administration import NOW
from tests.test_day_detail_retirement import prepare as prepare_day
from tests.test_stable_recording_worker import stable_config
from tests.test_usage_ledger import POST
from tests.test_verified_week_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    history_state,
    ledger,
    partition_recording,
    verified_week,
)
from tests.test_verified_week_retirement import (
    on_time_weekly_recording as source_weekly_recording,
)

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "source_weekly_recording",
    "partition_recording",
    "verified_week",
]


@pytest.fixture(autouse=True)
def fixed_source_cutoffs(monkeypatch):
    class HistoricalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = NOW + timedelta(seconds=200)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(partition_fixture, "datetime", HistoricalClock)
    monkeypatch.setattr(derivation_fixture, "datetime", HistoricalClock)


@pytest.fixture
def on_time_weekly_recording(source_weekly_recording, request):
    state = source_weekly_recording
    options = getattr(request, "param", {})
    options = options if isinstance(options, dict) else {}
    runtime = stable_config(state)
    if "source_limit" in options:
        runtime = runtime.model_copy(update={"source_limit": options["source_limit"]})
    graph = build_lyra_components(state[0].sessions, runtime, clock=lambda: state[4]["now"])
    ticks = 0

    def posting_clock():
        nonlocal ticks
        ticks += 1
        if options.get("advance_clock", False):
            # A full real ledger segment must be indexed after its last posting.
            # Keep the shared pump/index clock consistent with receipt ordering.
            state[4]["now"] += timedelta(microseconds=1)
            return state[4]["now"]
        return state[4]["now"] + timedelta(microseconds=ticks)

    # Real posting finishes its receipt after stamping its entry. A frozen
    # clock hid that valid ordering in retained-body reconstruction tests.
    graph.pump.jobs.stable_recorder.ledger.clock = posting_clock
    for _ in range(options.get("pump_ticks", 8)):
        assert not graph.run_once()["failures"]
    assert state[4]["now"] < datetime(2026, 11, 23, tzinfo=UTC)
    return state


def prepared(state):
    schedules, definition, incoming, _, graph, clock, *_ = state
    _, _, work, claim, first, context, details, builds, _, _ = prepare_day(state)
    # Capsule tests start after the source owner finished its bounded raw/proof stage.
    # Exercise all seven real immutable day summaries and their guarded body exits.
    checked = schedules.evidence_review(definition, incoming.week).checked_days
    days = daily_coverage_targets(definition, incoming.week)
    for day, source in zip(days, checked, strict=True):
        request = SealCompletedBuild(
            plan_id=day.plan_id,
            expected_snapshot_fingerprint=source.snapshot_fingerprint,
            before=day.query.end_at + timedelta(days=6),
            timezone="UTC",
        )
        for _ in range(8):
            status = builds.inspect(request)
            if status.next_batch is None:
                break
            builds.retire(
                BuildProofMaintenanceContext(request_id="derivation-fixture"), status.next_batch
            )
        else:
            pytest.fail("Fixture day working proofs did not finish")
        target = DayDetailTarget(
            **first.model_dump(
                exclude={
                    "build_plan_id",
                    "snapshot_id",
                    "expected_snapshot_fingerprint",
                    "expected_rollup_fingerprint",
                }
            ),
            build_plan_id=day.plan_id,
            snapshot_id=day.snapshot_id,
            expected_snapshot_fingerprint=source.snapshot_fingerprint,
            expected_rollup_fingerprint=source.rollup_fingerprint,
        )
        with schedules.sessions.begin() as db:
            details.retire_in_transaction(db, context, target)
    assert work.finish(
        claim,
        RetentionStep(
            state="completed", stage="done", detail={"proof_day_index": 7, "detail_day_index": 7}
        ),
    )
    plan = DerivationRetentionPlan(
        plan_id=definition.id,
        definition_fingerprint=definition.fingerprint,
        source=incoming.batch.source,
        timezone=definition.calendar.timezone,
    )
    service = DerivationArtifactMaintenance(
        schedules.sessions, (plan,), enabled=True, clock=schedules.clock
    )
    return schedules, definition, incoming, graph, clock, service


def test_expiry_keeps_original_success_and_reports_without_recreating_measurements(verified_week):
    schedules, definition, incoming, graph, _, service = prepared(verified_week)
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    recorder = graph.pump.jobs.stable_recorder
    assert recorder is not None
    with schedules.sessions() as db:
        ids = tuple(UUID(id) for id in db.scalars(select(UsageDerivation.id)))
        originals = {id: recorder.derivations.exact(id) for id in ids}
        ledger_before = tuple(
            db.scalars(select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id))
        )
    assert service.discover() == 1 and service.discover() == 0
    first = service.run_once()
    assert first["state"] == "ready" and first["retired"] > 0 and first["removed_bytes"] > 0, first
    with schedules.sessions() as db:
        operation_ids = tuple(
            UUID(id) for id in db.scalars(select(StableRecordingLinkRow.operation_id))
        )
        evidence = StableWindowRecordingRepository().evidence_for_operations(db, operation_ids)
        retired = db.scalar(select(DerivationRetirementRow.derivation_id).limit(1))
        capsule = DerivationRetirementRepository(db).get(UUID(retired))
        anchor = next(
            e
            for e in evidence.values()
            if e.recording.request.derivation_id
            not in {UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id))}
        )
        anchor_id = anchor.recording.request.derivation_id
        anchor_entry = UsageLedgerRepository(db).entry(anchor.recording.ledger.entries[0])
        size = db.scalar(
            select(
                func.length(UsageDerivation.canonical_request)
                + func.length(UsageDerivation.canonical_result)
            ).where(UsageDerivation.id == str(anchor_id))
        )
        values = {
            **capsule.model_dump(exclude={"fingerprint"}),
            "provenance": capture_derivation_provenance(originals[anchor_id]),
            "recording": anchor.recording,
            "entry_fingerprint": anchor_entry.fingerprint,
            "original_canonical_bytes": size,
        }
        draft = DerivationRetirement.model_construct(**values, fingerprint="0" * 64)
        forged = DerivationRetirement(**values, fingerprint=draft.content_fingerprint())
    with pytest.raises(DBAPIError, match="source differs"), schedules.sessions.begin() as db:
        DerivationRetirementRepository(db).append(forged)
    assert service.run_once()["state"] == "completed"
    assert service.next_due_at() is None and service.run_once()["state"] == "idle"
    with schedules.sessions() as db:
        retired_ids = tuple(
            UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id))
        )
        assert 0 < len(retired_ids) < len(ids)  # Last recorded evidence per run remains available.
        for id in retired_ids:
            capsule = DerivationRetirementRepository(db).get(id)
            assert capsule.provenance.receipt == originals[id].receipt.model_copy(
                update={"duplicate": False}
            )
            replay = StableWindowRecordingRepository().get(db, capsule.recording.request)
            assert replay.model_copy(update={"duplicate": False}) == capsule.recording
            batch = StableWindowRecordingRepository().evidence_for_operations(db, (replay.id,))
            assert batch[replay.id].recording == capsule.recording
        assert (
            tuple(
                db.scalars(
                    select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id)
                )
            )
            == ledger_before
        )
    for id in retired_ids:
        with pytest.raises(DomainError) as expired:
            recorder.derivations.exact(id)
        assert expired.value.status == 410 and expired.value.code == "USAGE_DETAIL_EXPIRED"
        old = originals[id]
        replay = recorder.derivations.record(
            UsageDerivationContext(request_id="retired-replay"), old.artifact.request
        )
        assert replay.duplicate and replay.result_fingerprint == old.receipt.result_fingerprint
        with schedules.sessions() as db:
            capsule = DerivationRetirementRepository(db).get(id)
        assert recorder.record(POST, capsule.recording.request).duplicate
        with pytest.raises(DomainError) as conflict:
            recorder.derivations.record(
                UsageDerivationContext(request_id="retired-conflict"),
                old.artifact.request.model_copy(
                    update={"identity_revision": old.artifact.request.identity_revision + 1}
                ),
            )
        assert conflict.value.status == 409
    for id in set(ids) - set(retired_ids):
        assert recorder.derivations.exact(id) == originals[id]
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    for sql in (
        "UPDATE usage_derivations SET canonical_result=canonical_result",
        "DELETE FROM usage_derivations",
        "UPDATE usage_derivation_retirements SET fingerprint=fingerprint",
        "DELETE FROM usage_derivation_retirements",
    ):
        with pytest.raises(DBAPIError, match="immutable"), schedules.sessions.begin() as db:
            db.execute(text(sql))


def test_failed_batch_rolls_back_bodies_and_retries_only_after_its_deadline(verified_week):
    schedules, _, _, _, clock, service = prepared(verified_week)
    assert service.discover() == 1
    engine = schedules.sessions.kw["bind"]

    def interrupt(connection, cursor, statement, *args):
        if statement.lower().startswith("insert into audit_logs"):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture audit is unavailable", 503)

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        first = service.run_once()
        assert first["state"] == "waiting"
        assert service.next_due_at() == clock["now"] + timedelta(seconds=60)
        assert service.run_once()["state"] == "idle"
        clock["now"] += timedelta(seconds=60)
        assert service.run_once()["state"] == "waiting"
        clock["now"] += timedelta(seconds=120)
        assert service.run_once()["state"] == "failed"
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert first["state"] == "waiting" and first["retired"] == 0
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(DerivationRetirementRow)) == 0
    assert service.next_due_at() is None and service.failed_count() == 1
    assert service.run_once()["state"] == "idle"
    progress = service.recent()[0]
    with pytest.raises(DomainError) as stale:
        service.retry(
            UUID(progress["work_id"]),
            datetime.fromisoformat(progress["updated_at"]) - timedelta(seconds=1),
        )
    assert stale.value.status == 409
    service.retry(UUID(progress["work_id"]), datetime.fromisoformat(progress["updated_at"]))
    assert service.failed_count() == 0
    assert service.run_once()["retired"] > 0


def test_postgresql_second_maintainer_skips_locked_work_and_replay_keeps_first_success(
    verified_week,
):
    if verified_week[0].sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL row and advisory locks")
    schedules, _, _, graph, _, service = prepared(verified_week)
    service.discover()
    recorder = graph.pump.jobs.stable_recorder
    with schedules.sessions() as db:
        receipts = StableWindowRecordingRepository().evidence_for_operations(
            db, tuple(UUID(id) for id in db.scalars(select(StableRecordingLinkRow.operation_id)))
        )
    entered, release = Event(), Event()
    selected = []
    engine = schedules.sessions.kw["bind"]

    def pause(connection, cursor, statement, parameters, *args):
        if (
            statement.lower().startswith("insert into usage_derivation_retirements")
            and not entered.is_set()
        ):
            bindings = parameters[0] if isinstance(parameters, (tuple, list)) else parameters
            selected.append(
                next(
                    value
                    for key, value in bindings.items()
                    if key == "operation_id" or key.startswith("operation_id__")
                )
            )
            entered.set()
            assert release.wait(5)

    event.listen(engine, "before_cursor_execute", pause)
    try:
        with schedules.sessions.begin() as registering, ThreadPoolExecutor(max_workers=3) as pool:
            protect_pending_recording_in_transaction(registering)
            first = pool.submit(service.run_once)
            try:
                assert entered.wait(5), first.result(timeout=1)
                second = pool.submit(service.run_once)
                assert second.result(timeout=3)["state"] == "idle"
                receipt = receipts[UUID(selected[0])].recording
                replay = pool.submit(recorder.record, POST, receipt.request)
            finally:
                release.set()
            assert first.result(timeout=5)["retired"] > 0
            assert replay.result(timeout=5).model_copy(update={"duplicate": False}) == receipt
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", pause)
    assert service.run_once()["state"] == "completed"
