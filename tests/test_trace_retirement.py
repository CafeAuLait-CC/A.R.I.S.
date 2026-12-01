"""Source retirement keeps progress/replay, without retaining old per-packet trace bodies."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.verified_week_retention import retire_next_verified_week_batch
from aris.core.contracts import DomainError
from aris.modules.lyra.models import UsageLedgerEntryRow
from aris.modules.lyra.retention_capture_service import protect_pending_recording_in_transaction
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext, canonical_trace
from aris.modules.lyra.trace_provenance import (
    capture_trace_provenance,
    trace_provenance_fingerprint,
)
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan, TraceRetirement
from aris.modules.lyra.trace_retirement_service import TraceArtifactMaintenance
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from tests.test_acceptance_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    source_weekly_recording,
    verified_week,
)
from tests.test_acceptance_retirement import (
    ready as acceptance_ready,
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
    schedules, definition, incoming, graph, clock, prior = acceptance_ready(state)
    plan = TraceRetentionPlan.model_validate(
        {**next(iter(prior.plans.values())).model_dump(), "trace": definition.configuration.trace}
    )
    service = TraceArtifactMaintenance(
        schedules.sessions, (plan,), enabled=True, clock=schedules.clock
    )
    assert service.discover() == 0
    assert prior.discover() == 1
    for _ in range(8):
        if prior.run_once()["state"] == "completed":
            break
    else:
        pytest.fail("Fixture acceptance maintenance did not complete")
    for _ in range(8):
        outcome = retire_next_verified_week_batch(
            schedules,
            definition,
            PayloadRetirementContext(request_id="trace-retirement-fixture"),
            week=incoming.week,
            expected_report_fingerprint=incoming.expected_report_fingerprint,
        )
        if outcome.state != "retired":
            break
    else:
        pytest.fail("Fixture source retirement did not finish")
    assert service.discover() == 1 and service.discover() == 0
    with schedules.sessions() as db:
        archive = state[3]
        source = archive.retention_state_in_transaction(db, plan.source)
        ids = TraceRetirementWorkRepository(db).candidates(
            plan.trace.consumer_id, source.retired_through_seq, schedules.clock(), None
        )
    assert ids, "Fixture must retire real bound source traces"
    return schedules, definition, incoming, graph, clock, service, ids


def test_retired_trace_replays_exact_source_and_pipeline_and_keeps_original_reports(
    verified_week, monkeypatch
):
    schedules, definition, incoming, graph, _, service, ids = ready(verified_week)
    producer = graph.pump.pipelines[0]
    id = ids[0][0]
    original = producer.trace.exact(id)
    batch = producer.exact(id)
    position = producer.trace.position()
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    with schedules.sessions() as db:
        before = tuple(
            db.scalars(select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id))
        )
        prefix = SourcePrefixRepository(db).eligible(
            definition.configuration.trace,
            weekly_report_period(definition.calendar, incoming.week).end_at,
            position.revision,
        )
        work = service.recent()[0]
    # A fully rehashed header still cannot change an original request's historical context.
    header = capture_trace_provenance(original)
    altered = header.model_copy(
        update={"context": UsageTraceConsumeContext(request_id="forged-history")}
    )
    altered = altered.model_copy(update={"fingerprint": trace_provenance_fingerprint(altered)})
    from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository

    with schedules.sessions() as db:
        parent = RetentionWorkRepository(db).get(UUID(work["work_id"]))
    values = dict(
        work_id=parent.request.id,
        work_fingerprint=parent.request.fingerprint,
        plan=next(iter(service.plans.values())),
        week=incoming.week,
        provenance=altered,
        source_retired_through_seq=original.position.after_seq,
        prefix=prefix.reference(),
        retired_at=service._now(),
        original_canonical_bytes=len(canonical_trace(original).encode()),
    )
    unchecked = TraceRetirement.model_construct(**values, fingerprint="0" * 64)
    forged = TraceRetirement(**values, fingerprint=unchecked.content_fingerprint())
    with pytest.raises(DBAPIError, match="source differs"), schedules.sessions.begin() as db:
        TraceRetirementRepository(db).append_many((forged,))
    engine = schedules.sessions.kw["bind"]
    if engine.dialect.name == "postgresql":
        entered, release = Event(), Event()

        def pause(connection, cursor, statement, *args):
            if (
                statement.lower().startswith("insert into usage_trace_retirements")
                and not entered.is_set()
            ):
                entered.set()
                assert release.wait(5)

        event.listen(engine, "before_cursor_execute", pause)
        try:
            with (
                schedules.sessions.begin() as registering,
                ThreadPoolExecutor(max_workers=3) as pool,
            ):
                protect_pending_recording_in_transaction(registering)
                first = pool.submit(service.run_once)
                try:
                    assert entered.wait(5), first.result(timeout=1)
                    assert pool.submit(service.run_once).result(timeout=3)["state"] == "idle"
                    replay = pool.submit(
                        producer.trace.consume,
                        UsageTraceConsumeContext(request_id="concurrent-replay"),
                        original.request,
                    )
                finally:
                    release.set()
                result = first.result(timeout=5)
                assert replay.result(timeout=5).duplicate
        finally:
            release.set()
            event.remove(engine, "before_cursor_execute", pause)
    else:
        result = service.run_once()
    assert result["retired"] > 0 and result["removed_bytes"] > 0
    assert service.run_once()["state"] == "completed"
    assert service.next_due_at() is None and service.run_once()["state"] == "idle"
    assert producer.trace.position() == position
    receipt = producer.trace.consume(
        UsageTraceConsumeContext(request_id="historical-repeat"), original.request
    )
    assert receipt.duplicate and receipt.position == original.position
    assert producer.consume(POST, batch.request).duplicate and producer.exact(id) == batch
    with pytest.raises(DomainError) as changed:
        producer.trace.consume(
            UsageTraceConsumeContext(request_id="changed"),
            original.request.model_copy(update={"through_seq": original.request.through_seq + 1}),
        )
    assert changed.value.status == 409
    with pytest.raises(DomainError) as expired:
        producer.trace.exact(id)
    assert expired.value.status == 410
    with schedules.sessions() as db:
        assert UsageTraceRepository(db).position_at(id) == original.position
        assert (
            tuple(
                db.scalars(
                    select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id)
                )
            )
            == before
        )
        assert TraceRetirementRepository(db).get(id).provenance.position == original.position
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    for sql in (
        "UPDATE usage_trace_records SET canonical_record=canonical_record",
        "DELETE FROM usage_trace_retirements",
        "UPDATE usage_trace_retirements SET fingerprint=fingerprint",
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(text(sql))
    with monkeypatch.context() as patch:
        patch.setattr(TraceRetirementRepository, "get", lambda *args: None)
        with pytest.raises(DomainError) as broken:
            producer.trace.exact(id)
        assert broken.value.status == 503


def test_trace_retirement_rolls_back_bodies_and_stops_retrying_after_three_failures(
    verified_week, monkeypatch
):
    schedules, _, _, producer, clock, service, ids = ready(verified_week)
    engine = schedules.sessions.kw["bind"]
    with schedules.sessions() as db:
        original = UsageTraceRepository(db).get(ids[0][0])
    from aris.modules.vega.usage_archive_service import VegaUsageArchive

    original_state = VegaUsageArchive.retention_state_in_transaction
    with monkeypatch.context() as patch:
        patch.setattr(
            VegaUsageArchive,
            "retention_state_in_transaction",
            lambda self, db, source: original_state(self, db, source).model_copy(
                update={"retired_through_seq": 0, "receipts_compacted_through_seq": 0}
            ),
        )
        waiting = service.run_once()
        assert waiting["state"] == "waiting" and waiting["reason"] == "WAITING_SOURCE_RETIREMENT"
        assert service.run_once()["state"] == "idle" and service.failed_count() == 0
        assert service.next_due_at() > clock["now"] + timedelta(days=6)
    clock["now"] = service.next_due_at()

    def interrupt(connection, cursor, statement, *args):
        if statement.lower().startswith("insert into audit_logs"):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture audit unavailable", 503)

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        for seconds, expected in ((0, "waiting"), (60, "waiting"), (120, "failed")):
            clock["now"] += timedelta(seconds=seconds)
            result = service.run_once()
            assert result["state"] == expected and result["retired"] == 0
            assert service.run_once()["state"] == "idle"
            with schedules.sessions() as db:
                assert not db.scalar(select(func.count()).select_from(TraceRetirementRow))
                assert UsageTraceRepository(db).get(ids[0][0]) == original
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert service.next_due_at() is None and service.failed_count() == 1
    progress = service.recent()[0]
    service.retry(UUID(progress["work_id"]), datetime.fromisoformat(progress["updated_at"]))
    assert service.run_once()["retired"] > 0
