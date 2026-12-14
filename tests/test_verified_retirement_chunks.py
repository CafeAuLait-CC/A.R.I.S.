"""Atomic bounded cleanup amortizes weekly evidence checks without extending authority."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition import verified_week_retention as retirement
from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.retention_capture_service import require_pending_source_in_transaction
from aris.modules.vega.archive_guard_service import protect_archive_sources_in_transaction
from aris.modules.vega.models import AgentMessage
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from aris.modules.vega.payload_retirement_service import VegaPayloadMaintenance
from tests.test_verified_week_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    retention_state,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "verified_week",
]


@pytest.fixture
def chunk_source(verified_week, monkeypatch):
    schedules, definition, incoming, archive, *_ = verified_week
    assert definition.configuration.trace.continuity.owner_accounting == "independent_users"

    class RetentionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = schedules.clock() + timedelta(seconds=1)
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr("aris.modules.vega.payload_retirement_service.datetime", RetentionClock)
    return schedules, definition, incoming, archive


def execute(state, *, max_batches=4):
    schedules, definition, incoming, _ = state
    return retirement.retire_next_verified_week_batch(
        schedules,
        definition,
        PayloadRetirementContext(request_id="fixture-atomic-retirement-chunk"),
        week=incoming.week,
        expected_report_fingerprint=incoming.expected_report_fingerprint,
        max_batches=max_batches,
    )


@pytest.mark.parametrize(
    "on_time_weekly_recording", [{"owner_accounting": "independent_users"}], indirect=True
)
@pytest.mark.parametrize(
    "verified_week", [{"extra": 600, "weekly_ticks": 256, "health_scan_ticks": 16}], indirect=True
)
def test_chunk_rolls_back_all_batches_then_yields_and_reuses_one_current_capture(
    chunk_source, monkeypatch
):
    schedules, definition, incoming, archive = chunk_source
    source = incoming.batch.source
    before = retention_state(archive, source)
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    with schedules.sessions() as db:
        audit_before = db.scalar(select(func.count()).select_from(AuditEntry))

    actual = VegaPayloadMaintenance.retire_in_transaction
    calls = 0

    def interrupt(self, db, context, request):
        nonlocal calls
        calls += 1
        receipt = actual(self, db, context, request)
        if calls == 2:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Injected second-batch failure", 503)
        return receipt

    with monkeypatch.context() as patch:
        patch.setattr(VegaPayloadMaintenance, "retire_in_transaction", interrupt)
        with pytest.raises(DomainError, match="second-batch failure"):
            execute(chunk_source)
    assert calls == 2 and retention_state(archive, source) == before
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AuditEntry)) == audit_before

    # A real bad original in the second page also rolls the first page back.
    with schedules.sessions.begin() as db:
        row = db.scalar(select(AgentMessage).where(AgentMessage.seq == 200))
        original_fingerprint = row.fingerprint
        row.fingerprint = "f" * 64
    with pytest.raises(DomainError):
        execute(chunk_source)
    assert retention_state(archive, source) == before
    with schedules.sessions.begin() as db:
        row = db.scalar(select(AgentMessage).where(AgentMessage.seq == 200))
        row.fingerprint = original_fingerprint
        assert db.scalar(select(func.count()).select_from(AuditEntry)) == audit_before

    for invalid in (0, 5, True):
        with pytest.raises(ValueError, match="one to four"):
            execute(chunk_source, max_batches=invalid)

    # A slow first batch returns its locks rather than forcing all four batches.
    with monkeypatch.context() as patch:
        clock = iter((0.0, 7.0))
        patch.setattr(retirement, "monotonic", lambda: next(clock))
        first = execute(chunk_source)
    assert len(first.receipts) == 1 and first.retired_payloads == 128
    assert first.preview.payload_prefix.through_seq - first.preview.payload_prefix.first_seq == 511

    original_capture = retirement.week_retention_in_transaction
    captures = 0

    def capture(*args, **kwargs):
        nonlocal captures
        captures += 1
        return original_capture(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(retirement, "week_retention_in_transaction", capture)
        result = execute(chunk_source)
    assert captures == 1 and len(result.receipts) == 4
    assert 384 < result.retired_payloads <= 512
    assert all(0 < row.retired_payloads <= 128 and not row.duplicate for row in result.receipts)
    assert result.receipts[0].first_seq == first.receipt.through_seq + 1
    assert retention_state(archive, source).retired_through_seq == result.receipt.through_seq
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AuditEntry)) == audit_before + 5
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report


@pytest.mark.parametrize(
    "on_time_weekly_recording", [{"owner_accounting": "independent_users"}], indirect=True
)
@pytest.mark.parametrize(
    "verified_week", [{"extra": 300, "weekly_ticks": 128, "health_scan_ticks": 8}], indirect=True
)
def test_postgresql_chunk_holds_source_registration_and_ledger_until_all_batches_commit(
    chunk_source, monkeypatch
):
    schedules, _, incoming, archive = chunk_source
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires independent PostgreSQL connections and advisory locks")
    source = incoming.batch.source
    reached, release = Event(), Event()
    actual = VegaPayloadMaintenance.retire_in_transaction
    calls = 0

    def hold(self, db, context, request):
        nonlocal calls
        calls += 1
        receipt = actual(self, db, context, request)
        if calls == 2:
            reached.set()
            assert release.wait(8), "Fixture did not release the chunk"
        return receipt

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(VegaPayloadMaintenance, "retire_in_transaction", hold)
        future = pool.submit(execute, chunk_source)
        try:
            assert reached.wait(8), "Chunk did not reach its second original batch"
            # Another connection still sees neither uncommitted prefix nor receipts.
            assert retention_state(archive, source).retired_through_seq == 0
            for contender in (
                lambda db: protect_archive_sources_in_transaction(db, source),
                lambda db: require_pending_source_in_transaction(db, source, 3),
                lambda db: UsageLedgerRepository(db).lock("node", source.node_id, timeout_ms=None),
            ):
                with schedules.sessions() as db:
                    db.execute(text("SET LOCAL lock_timeout = '100ms'"))
                    with pytest.raises(DBAPIError) as busy:
                        contender(db)
                    assert busy.value.orig.sqlstate == "55P03"
        finally:
            release.set()
        result = future.result(timeout=10)
    assert len(result.receipts) >= 2
    assert retention_state(archive, source).retired_through_seq == result.receipt.through_seq
    with schedules.sessions() as db, pytest.raises(DomainError) as expired:
        require_pending_source_in_transaction(db, source, 3)
    assert expired.value.code == "DEPENDENCY_UNAVAILABLE"
    assert "retired payloads" in expired.value.message
