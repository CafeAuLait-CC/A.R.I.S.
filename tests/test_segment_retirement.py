"""Expired internal analysis remains distinct from saved usage and current source progress."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.modules.lyra.models import UsageLedgerEntryRow, UsageResidencySegmentRow
from aris.modules.lyra.segment_provenance import capture_segment_provenance
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementRow
from aris.modules.lyra.segment_retirement_repo import SegmentSetRetirementRepository
from aris.modules.lyra.segment_retirement_schemas import SegmentSetRetirement
from aris.modules.lyra.segment_retirement_service import SegmentSetArtifactMaintenance
from aris.modules.lyra.segment_retirement_work_repo import SegmentSetRetirementWorkRepository
from aris.modules.lyra.segment_store_repo import ResidencySegmentRepository
from aris.modules.lyra.segment_store_schemas import ResidencySegmentLookup
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository
from tests.test_trace_retirement import (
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
from tests.test_trace_retirement import ready as trace_ready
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
    schedules, definition, incoming, graph, clock, prior, ids = trace_ready(state)
    service = SegmentSetArtifactMaintenance(schedules.sessions, prior, enabled=True)
    assert service.discover() == 0
    assert prior.run_once()["retired"] > 0
    assert prior.run_once()["state"] == "completed"
    assert service.discover() == 1 and service.discover() == 0
    with schedules.sessions() as db:
        rows = service.recent()
        candidates = SegmentSetRetirementWorkRepository(db).candidates(
            UUID(rows[0]["work_id"]), None
        )
        assert candidates
        for id, source_id, _, _ in candidates:
            original = ResidencySegmentRepository(db).get(id)
            if original.analysis.segments:
                source = TraceRetirementRepository(db).get(source_id)
                break
        else:
            pytest.fail("The fixture must include a real nonempty segment lookup")
    return (
        schedules,
        definition,
        incoming,
        graph.pump.pipelines[0],
        clock,
        service,
        original,
        source,
    )


def original_rows(sessions):
    with sessions() as db:
        ledger = tuple(
            db.scalars(select(UsageLedgerEntryRow.canonical_entry).order_by(UsageLedgerEntryRow.id))
        )
        index = tuple(
            tuple(row)
            for row in db.execute(
                select(*UsageResidencySegmentRow.__table__.c).order_by(UsageResidencySegmentRow.id)
            )
        )
    return ledger, index


def test_segment_retirement_keeps_reports_pipeline_receipt_and_index_and_expires_internal_body(
    verified_week, monkeypatch
):
    schedules, definition, incoming, producer, _, service, original, source = ready(verified_week)
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    batch = producer.exact(source.provenance.request.id)
    before = original_rows(schedules.sessions)
    engine = schedules.sessions.kw["bind"]
    if engine.dialect.name == "postgresql":
        entered, release = Event(), Event()

        def pause(connection, cursor, statement, *args):
            if (
                statement.lower().startswith("insert into usage_segment_set_retirements")
                and not entered.is_set()
            ):
                entered.set()
                assert release.wait(5)

        event.listen(engine, "before_cursor_execute", pause)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                saving = pool.submit(service.run_once)
                try:
                    assert entered.wait(5), saving.result(timeout=1)
                    assert producer.segments.exact(original.request.id) == original
                    assert pool.submit(service.run_once).result(timeout=3)["state"] == "idle"
                finally:
                    release.set()
                result = saving.result(timeout=5)
        finally:
            release.set()
            event.remove(engine, "before_cursor_execute", pause)
    else:
        result = service.run_once()
    assert result["retired"] > 0 and result["removed_bytes"] > 0
    assert service.run_once()["state"] == "completed"
    assert service.next_due_at() is None and service.run_once()["state"] == "idle"
    assert original_rows(schedules.sessions) == before
    assert (
        producer.consume(POST, batch.request).duplicate
        and producer.exact(batch.request.source.id) == batch
    )
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    calls = [
        lambda: producer.segments.exact(original.request.id),
        lambda: producer.segments.reverify(original.request.id),
        lambda: producer.segments.record(POST, original.request),
    ]
    if original.analysis.segments:
        part = original.analysis.segments[0]
        query = ResidencySegmentLookup(
            consumer_id=source.plan.trace.consumer_id,
            run_id=part.run_at_segment_end.id,
            after_interval=part.interval_offset,
            through_interval=part.run_at_segment_end.intervals,
        )
        calls.append(lambda: producer.segments.lookup(query))
    for call in calls:
        with pytest.raises(DomainError) as expired:
            call()
        assert expired.value.status == 410
    with schedules.sessions() as db:
        kept = SegmentSetRetirementRepository(db).get(original.request.id)
        assert kept.provenance == capture_segment_provenance(original)
    for sql in (
        "UPDATE usage_residency_segment_sets SET canonical_record=canonical_record",
        "DELETE FROM usage_segment_set_retirements",
        "UPDATE usage_segment_set_retirements SET fingerprint=fingerprint",
        "UPDATE usage_segment_set_retirement_work SET retired_count=retired_count",
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(text(sql))
    if engine.dialect.name == "postgresql":
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(text("TRUNCATE usage_segment_set_retirements CASCADE"))
    with monkeypatch.context() as patch:
        patch.setattr(SegmentSetRetirementRepository, "get", lambda *args: None)
        with pytest.raises(DomainError) as broken:
            producer.segments.exact(original.request.id)
        assert broken.value.status == 503
    with pytest.raises(RuntimeError, match="Expired segment bodies"):
        command.downgrade(Config("alembic.ini"), "0078")


def test_segment_retirement_binds_original_metadata_rolls_back_and_stops_retries(
    verified_week, monkeypatch
):
    schedules, _, _, producer, clock, service, original, source = ready(verified_week)
    command.downgrade(Config("alembic.ini"), "0078")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    assert service.discover() == 1
    header = capture_segment_provenance(original).model_copy(update={"event_id": uuid4()})
    header = header.model_copy(update={"fingerprint": header.content_fingerprint()})
    fields = dict(
        work_id=source.work_id,
        trace_retirement_id=source.id,
        trace_retirement_fingerprint=source.fingerprint,
        provenance=header,
        retired_at=schedules.clock(),
        original_canonical_bytes=len(canonical_trace(original).encode()),
    )
    unchecked = SegmentSetRetirement.model_construct(**fields, fingerprint="0" * 64)
    forged = SegmentSetRetirement(**fields, fingerprint=unchecked.content_fingerprint())
    with pytest.raises(DBAPIError, match="source differs"), schedules.sessions.begin() as db:
        SegmentSetRetirementRepository(db).append_many((forged,))
    append = SegmentSetRetirementRepository.append_many

    def interrupted(self, values):
        append(self, values)
        raise RuntimeError("synthetic interrupted segment retirement")

    with monkeypatch.context() as patch:
        patch.setattr(SegmentSetRetirementRepository, "append_many", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            service.run_once()
    assert producer.segments.exact(original.request.id) == original
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(SegmentSetRetirementRow)) == 0
    with monkeypatch.context() as patch:
        patch.setattr(TraceRetirementWorkRepository, "other_recording_pins", lambda *args: True)
        for attempt in range(3):
            result = service.run_once()
            assert result["state"] == ("waiting" if attempt < 2 else "failed")
            assert service.run_once()["state"] == "idle"
            clock["now"] += timedelta(minutes=3)
    assert service.next_due_at() is None and service.failed_count() == 1
    recent = service.recent()[0]
    from datetime import datetime

    updated = datetime.fromisoformat(recent["updated_at"])
    with pytest.raises(DomainError) as stale:
        service.retry(source.work_id, updated - timedelta(seconds=1))
    assert stale.value.status == 409
    service.retry(source.work_id, updated)
    assert service.run_once()["retired"] > 0
    assert service.run_once()["state"] == "completed" and service.failed_count() == 0
