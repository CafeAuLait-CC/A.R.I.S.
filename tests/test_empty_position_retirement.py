"""Independent nonresident exits preserve named history and saved usage authority."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from aris.apps.composition.daily_coverage import verify_daily_coverage
from aris.apps.composition.weekly_retention import preview_week_retention
from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig, run_tick
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.empty_position_models import EmptyTracePositionWorkRow
from aris.modules.lyra.empty_position_service import EmptyTracePositionMaintenance
from aris.modules.lyra.pipeline_retirement_service import PipelineBatchRowMaintenance
from aris.modules.lyra.trace_attestation_schemas import TraceAttestationRequest
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_capsule_repo import EmptyTracePositionRepository
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConsumeContext,
    UsageTraceConsumeRequest,
)
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.vega import service as vega_service
from tests.test_administration import NOW
from tests.test_heartbeat import beat, heartbeat
from tests.test_resource_telemetry import put, resource_batch
from tests.test_trace_capsule_retirement import (
    CONTEXT,
    admin_state,
    closed_capsules,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    partition_recording,
    verified_week,
)
from tests.test_trace_capsule_retirement import (
    on_time_weekly_recording as original_on_time_weekly_recording,
)
from tests.test_trace_capsule_retirement import (
    source_weekly_recording as original_source_weekly_recording,
)

__all__ = [
    "admin_state",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "original_on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "original_source_weekly_recording",
    "verified_week",
]


@pytest.fixture
def source_weekly_recording(original_source_weekly_recording, monkeypatch):
    # Feed actual idle reports before either original consumer closes the week.
    # Existing busy/closing receipts retain their original identities.
    state = original_source_weekly_recording
    records, clock, client = state[0].evidence.records, state[4], state[2][4]
    start = records.position().after_seq
    received = NOW + timedelta(seconds=500)

    class IdleClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return received.astimezone(tz) if tz else received.replace(tzinfo=None)

    with monkeypatch.context() as patch:
        patch.setattr(vega_service, "datetime", IdleClock)
        for offset in range(6):
            observed = NOW + timedelta(seconds=175 + 15 * offset)
            payload = resource_batch(seq=start + 2 * offset + 1, observed_at=observed)
            payload["resources"]["compute"].update(reported_processes=0, gpus=[])
            payload["sent_at"] = received.isoformat()
            assert put(client, payload).status_code == 200
            assert (
                beat(
                    client,
                    heartbeat(
                        seq=start + 2 * offset + 2,
                        observed_at=observed.isoformat(),
                        sent_at=received.isoformat(),
                    ),
                ).status_code
                == 200
            )
    clock["now"] = received + timedelta(seconds=1)
    while records.position().after_seq < start + 12:
        receipt = records.consume(
            UsageTraceConsumeContext(request_id="real-idle-tail"),
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=records.configuration.fingerprint,
                expected_revision=records.position().revision,
                through_seq=start + 12,
                limit=8,
            ),
        )
        stored = records.exact(receipt.id)
        state[0].evidence.attestations.record(
            UsageTraceConsumeContext(request_id="real-idle-proof"),
            TraceAttestationRequest(
                id=uuid4(),
                record_id=receipt.id,
                expected_record_fingerprint=stored.fingerprint,
                source_cutoff=clock["now"],
            ),
        )
    return state


@pytest.fixture
def on_time_weekly_recording(original_on_time_weekly_recording, monkeypatch):
    state = original_on_time_weekly_recording
    records, clock, client = state[0].evidence.records, state[4], state[2][4]
    last = records.position().after_seq
    boundary = datetime(2026, 11, 23, 0, 0, 15, tzinfo=UTC)

    class BoundaryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return boundary.astimezone(tz) if tz else boundary.replace(tzinfo=None)

    with monkeypatch.context() as patch:
        patch.setattr(vega_service, "datetime", BoundaryClock)
        payload = resource_batch(seq=last + 1, observed_at=boundary)
        payload["resources"]["compute"].update(reported_processes=0, gpus=[])
        payload["sent_at"] = boundary.isoformat()
        assert put(client, payload).status_code == 200
        assert (
            beat(
                client,
                heartbeat(
                    seq=last + 2, observed_at=boundary.isoformat(), sent_at=boundary.isoformat()
                ),
            ).status_code
            == 200
        )
    clock["now"] = boundary + timedelta(seconds=1)
    receipt = records.consume(
        UsageTraceConsumeContext(request_id="real-new-week"),
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=records.configuration.fingerprint,
            expected_revision=records.position().revision,
            through_seq=last + 2,
            limit=8,
        ),
    )
    stored = records.exact(receipt.id)
    state[0].evidence.attestations.record(
        UsageTraceConsumeContext(request_id="real-new-week-proof"),
        TraceAttestationRequest(
            id=uuid4(),
            record_id=receipt.id,
            expected_record_fingerprint=stored.fingerprint,
            source_cutoff=clock["now"],
        ),
    )
    return state


def finish(owner, maximum=16):
    retired = 0
    for _ in range(maximum):
        result = owner.run_once()
        assert result["state"] in {"ready", "waiting", "completed"}, result
        retired += result.get("retired", 0)
        if result["state"] != "ready":
            return {**result, "retired": retired}
    pytest.fail("Bounded original maintenance did not reach a stable boundary")


def successor_report(state, database_url):
    schedules, definition, incoming, _, graph, clock, *_ = state
    week = incoming.week + timedelta(days=7)
    clock["now"] = max(
        clock["now"], weekly_report_period(definition.calendar, week).scheduled_for
    ) + timedelta(minutes=1)
    config = WeeklyCoverageConfig(
        enabled=True, environment="test", database_url=database_url, plans=(definition,)
    )
    for _ in range(128):
        result = run_tick(config, schedules, clock=schedules.clock)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Genuine successor daily/weekly report did not finish")
    assert schedules.verify_daily_week(CONTEXT, definition, week).week == week
    for day in schedules.evidence_review(definition, week).pending_days:
        verify_daily_coverage(schedules, definition, day, record=True, transaction_timeout_ms=30000)
    checked = preview_week_retention(schedules, definition, incoming.week)
    assert checked.successor_report_fingerprint is not None, checked.model_dump_json()
    # The first successor day really consumed the old final idle anchor.
    # Seal and retire that completed build's working proofs through their owner
    # before expecting the predecessor's original source gate to release it.
    day = daily_coverage_targets(definition, week)[0]
    first = schedules.evidence_review(definition, week).checked_days[0]
    builds = CompletedBuildMaintenance(schedules.sessions, clock=schedules.clock)
    request = SealCompletedBuild(
        plan_id=day.plan_id,
        expected_snapshot_fingerprint=first.snapshot_fingerprint,
        before=day.query.end_at + timedelta(days=6),
        timezone="UTC",
    )
    context = BuildProofMaintenanceContext(request_id="real-successor-working-proof-exit")
    builds.seal(context, request)
    for _ in range(16):
        current = builds.inspect(request)
        if current.next_batch is None:
            break
        builds.retire(context, current.next_batch)
    else:
        pytest.fail("Successor working proofs did not retire")


@pytest.mark.parametrize("verified_week", [{"source_prefix_limit": 1}], indirect=True)
@pytest.mark.parametrize("original_on_time_weekly_recording", [{"pump_ticks": 4}], indirect=True)
def test_nonresident_exit_keeps_named_counters_and_wakes_real_pipeline(
    verified_week,
    on_time_weekly_recording,
    monkeypatch,
    database_url,
    original_on_time_weekly_recording,
):
    successor_report(verified_week, database_url)
    schedules, definition, producer, clock, named = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording, protected_batches=2
    )
    assert named.discover() == 1
    finish(named)
    with schedules.sessions() as db:
        row = db.scalar(select(TraceCapsuleWorkRow))
        named_before = {c.name: getattr(row, c.name) for c in row.__table__.c}
        ids = tuple(UUID(id) for id in db.scalars(select(TraceRetirementRow.record_id)))
        references = TraceRetirementRepository(db).references(ids)
        before_headers = TraceRetirementRepository(db).detail_headers(ids)
    saved = schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week)
    successor_saved = schedules.verify_daily_week(
        CONTEXT, definition, verified_week[2].week + timedelta(days=7)
    )
    position = producer.trace.position()
    pipeline = PipelineBatchRowMaintenance(schedules.sessions, named, enabled=True)
    assert pipeline.discover() == 1
    assert finish(pipeline)["state"] == "waiting"
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    command.downgrade(Config("alembic.ini"), "0100")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    empty = EmptyTracePositionMaintenance(schedules.sessions, named.traces, enabled=True)
    assert empty.discover() == 1
    reader = WeekRetentionWorkService(schedules.sessions, (definition.id,))
    group = next(
        g for g in reader.recent_progress()[0].maintenance if g.group == "processing_details"
    )
    assert group.total_tasks == 3 and group.active_tasks == 1
    now = schedules.clock() + timedelta(seconds=1)
    monkeypatch.setattr(named.traces, "clock", lambda: now)
    finish(empty)
    with schedules.sessions() as db:
        work = db.scalar(select(EmptyTracePositionWorkRow))
        assert work.retired_count > 0
        assert db.scalar(select(TraceCapsuleWorkRow.retired_count)) == named_before["retired_count"]
        current = db.scalar(select(TraceCapsuleWorkRow))
        assert {c.name: getattr(current, c.name) for c in current.__table__.c} == named_before
        assert TraceRetirementRepository(db).references(ids) == references
        headers = TraceRetirementRepository(db).detail_headers(ids)
        assert {id: headers[id] for id in before_headers} == before_headers
        added = {id: h for id, h in headers.items() if id not in before_headers}
        assert added and all(
            h.assessment_scope == "retired_empty_trace_position" for h in added.values()
        )
        assert len(added) == work.retired_count
        assert (
            EmptyTracePositionRepository(db).first_remaining_named_revision(UUID(work.work_id))
            is None
        )
        with pytest.raises(DomainError) as expired:
            TraceRetirementRepository(db).get(next(iter(added)))
        assert expired.value.status == 410
    assert pipeline.discover() == 0 and pipeline.resumed_count == 1
    assert finish(pipeline)["retired"] > 0
    assert producer.trace.position() == position
    assert schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week) == saved
    assert (
        schedules.verify_daily_week(CONTEXT, definition, verified_week[2].week + timedelta(days=7))
        == successor_saved
    )
    with pytest.raises(RuntimeError, match="forward repair"):
        command.downgrade(Config("alembic.ini"), "0100")


def test_nonresident_inventory_requires_positive_empty_fields(settings, monkeypatch):
    import json
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    from sqlalchemy import create_engine, text

    path = Path("migrations/versions/0101_empty_trace_positions.py")
    spec = spec_from_file_location("empty_position_predicate_test", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    helpers = migration.load("0089_trace_capsule_details")
    engine = create_engine(settings.database_url)
    monkeypatch.setattr(helpers, "pg", lambda: engine.dialect.name == "postgresql")
    expression = migration.empty_detail(
        helpers, "CAST(:body AS JSONB)" if helpers.pg() else ":body"
    )

    def body(before, after):
        return {"provenance": {"before": before, "receipt": {"position": after}}}

    cases = [
        (body({"residency": None}, {"residency": None}), True),
        (body({"residency": {"open_runs": []}}, {"residency": None}), True),
        (body({}, {"residency": None}), False),
        (body({"residency": {}}, {"residency": None}), False),
        (body({"residency": {"open_runs": [1]}}, {"residency": None}), False),
        (body({"residency": {"open_runs": 0}}, {"residency": None}), False),
        ({}, False),
    ]
    try:
        with engine.connect() as db:
            for value, expected in cases:
                assert (
                    bool(db.scalar(text("SELECT " + expression), {"body": json.dumps(value)}))
                    is expected
                )
    finally:
        engine.dispose()


@pytest.mark.parametrize("verified_week", [{"source_prefix_limit": 1}], indirect=True)
@pytest.mark.parametrize("original_on_time_weekly_recording", [{"pump_ticks": 4}], indirect=True)
def test_nonresident_sql_authority_and_interrupted_body_write_roll_back(
    verified_week,
    on_time_weekly_recording,
    monkeypatch,
    database_url,
    original_on_time_weekly_recording,
):
    from sqlalchemy.exc import DBAPIError

    from aris.core.time import utc
    from aris.modules.lyra.retention_repo import RetentionRepository
    from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository

    successor_report(verified_week, database_url)
    schedules, _, _, clock, named = closed_capsules(
        verified_week, monkeypatch, on_time_weekly_recording, protected_batches=2
    )
    assert named.discover() == 1
    finish(named)
    empty = EmptyTracePositionMaintenance(schedules.sessions, named.traces, enabled=True)
    off = EmptyTracePositionMaintenance(schedules.sessions, named.traces)
    assert off.discover() == 0 and off.run_once()["state"] == "idle"
    assert empty.discover() == 1
    with schedules.sessions() as db:
        work = db.scalar(select(EmptyTracePositionWorkRow))
        id = UUID(work.work_id)
        ids = tuple(v[0] for v in EmptyTracePositionRepository(db).candidates(id, 0))
        values = TraceRetirementRepository(db).get_many(ids)
        original = next(v for v in values.values() if empty._selected_detail(v))
        old_body = db.get(TraceRetirementRow, str(original.provenance.receipt.id)).canonical_receipt
        header = empty._header(original, work.closed_receipt_fingerprint, schedules.clock())
        named_count = db.scalar(select(TraceCapsuleWorkRow.retired_count))
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        EmptyTracePositionRepository(db).replace(header, expected_original=old_body)
    updated_inside = False
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        work = db.get(EmptyTracePositionWorkRow, str(id))
        UsageTraceRepository(db).lock("consumer", original.plan.trace.consumer_id)
        RetentionRepository(db).lock_pending_sources(shared=False)
        work.state, work.transient_guard = "running", 1
        db.flush()
        EmptyTracePositionRepository(db).replace(header, expected_original=old_body)
        updated_inside = True
        # The independent deferred commit guard must reject the unfinished batch.
    assert updated_inside
    with schedules.sessions() as db:
        assert (
            db.get(TraceRetirementRow, str(original.provenance.receipt.id)).canonical_receipt
            == old_body
        )
        assert db.get(EmptyTracePositionWorkRow, str(id)).state == "ready"
    original_replace = EmptyTracePositionRepository.replace

    def interrupt(self, header, **kwargs):
        original_replace(self, header, **kwargs)
        raise DomainError("RETRYABLE_DATABASE_ERROR", "synthetic body-write interruption", 503)

    with monkeypatch.context() as patch:
        patch.setattr(EmptyTracePositionRepository, "replace", interrupt)
        for expected in ("waiting", "waiting", "failed"):
            result = empty.run_once()
            assert result["state"] == expected and result["retired"] == 0, result
            with schedules.sessions() as db:
                assert (
                    db.get(
                        TraceRetirementRow, str(original.provenance.receipt.id)
                    ).canonical_receipt
                    == old_body
                )
                assert db.scalar(select(TraceCapsuleWorkRow.retired_count)) == named_count
                assert db.get(EmptyTracePositionWorkRow, str(id)).retired_count == 0
            clock["now"] += timedelta(seconds=31)
    assert empty.next_due_at() is None and empty.discover() == 0 and empty.resumed_count == 0
    with schedules.sessions() as db:
        stamp = utc(db.get(EmptyTracePositionWorkRow, str(id)).updated_at)
    with pytest.raises(DomainError):
        empty.retry(id, stamp - timedelta(microseconds=1))
    empty.retry(id, stamp)
    assert finish(empty)["retired"] > 0
