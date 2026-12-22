from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text

from aris.core.access.models import RoleBinding
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import CreateCoverageStream
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.current_period_repo import CurrentPeriodCoverageRepository
from aris.modules.lyra.current_period_schemas import CurrentPeriodCoverageRequest
from aris.modules.lyra.current_period_service import CurrentPeriodCoverageService
from aris.modules.lyra.daily_session_occupancy import DailySessionOccupancy
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.session_occupancy import SessionOccupancyRule
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.lyra.window_schemas import UsageWindowQuery
from tests.test_administration import NOW
from tests.test_coverage_streams import (
    adjustments,
    admin_state,
    closed,
    consumer,
    coverage,
    derivations,
    fragments,
    history_state,
    incoming,
    ledger,
    partition_recording,
)
from tests.test_recorded_usage import reading_service
from tests.test_trace_consumer import CONTEXT
from tests.test_usage_ledger import POST

__all__ = [
    "adjustments",
    "admin_state",
    "closed",
    "consumer",
    "coverage",
    "derivations",
    "fragments",
    "history_state",
    "ledger",
    "partition_recording",
]


def setup(fragments):
    capture, state = fragments
    _, actor, other, ids = reading_service(state.ledger)
    config = capture.coverage.configuration
    day = coverage_day_query("node-a", NOW.date(), "UTC")
    stream = CoverageStreamService(capture)
    initial = stream.create(
        CONTEXT,
        CreateCoverageStream(
            id=coverage_day_id(config.fingerprint, day),
            query=day,
            expected_configuration_fingerprint=config.fingerprint,
        ),
    )
    request = CurrentPeriodCoverageRequest(
        query=UsageWindowQuery(
            node_id="node-a", start_at=day.start_at, end_at=NOW + timedelta(seconds=80)
        ),
        configuration=config,
        daily_snapshot_ids=(),
    )
    reader = CurrentPeriodCoverageService(capture.sessions, clock=capture.coverage.clock)
    return capture, state, stream, initial, reader, request, actor, other, ids


def test_current_period_reads_own_compacted_facts_with_explicit_missing_time(fragments):
    capture, state, stream, initial, reader, request, actor, other, _ = setup(fragments)
    absent = reader.read(actor, request)
    assert absent.own_verified_microseconds is None
    assert absent.pending_gpu_microseconds == 43280 * 1000000
    state.writer.record(POST, state.incoming)
    first = stream.advance(CONTEXT, incoming(initial))
    stream.advance(CONTEXT, incoming(first.state))
    statements = []

    def consolidated_only(conn, cursor, sql, *args):
        lower = sql.lower()
        assert "agent_messages" not in lower and "usage_ledger_entries" not in lower
        statements.append(sql)

    engine = capture.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", consolidated_only)
    try:
        result = reader.read(actor, request)
    finally:
        event.remove(engine, "before_cursor_execute", consolidated_only)
    assert result.own_verified_microseconds == 30_000_000
    assert result.parts[0].processed_until == NOW + timedelta(seconds=55)
    assert result.pending_gpu_microseconds == 25_000_000
    assert result.uncovered_gpu_microseconds > 0 and not result.quota_usage_available
    assert not result.current_identity_applied and not result.verified_short_gaps_included
    assert (
        str(other) not in result.model_dump_json() and "linux-user" not in result.model_dump_json()
    )
    assert len(statements) < 25  # Batched journal decode, not one SQL read per source step.
    tomorrow = request.model_copy(
        update={
            "query": request.query.model_copy(
                update={"end_at": NOW + timedelta(days=1, seconds=80)}
            ),
            "daily_snapshot_ids": (uuid4(),),
        }
    )
    reader.clock = lambda: NOW + timedelta(days=1, seconds=90)
    missing_day = reader.read(actor, tomorrow)
    assert len(missing_day.parts) == 2
    assert missing_day.own_verified_microseconds is None
    assert all(part.source_fingerprint is None for part in missing_day.parts)


def test_one_period_snapshot_binds_day_progress_even_at_midnight(fragments, monkeypatch):
    _, state, stream, initial, reader, request, actor, _, _ = setup(fragments)
    state.writer.record(POST, state.incoming)
    stream.advance(CONTEXT, incoming(initial))
    original = CoverageStreamRepository.get
    reads = []

    def tracked(repo, key):
        reads.append(key)
        return original(repo, key)

    monkeypatch.setattr(CoverageStreamRepository, "get", tracked)
    coverage, progress = reader.read_with_progress(actor, request)
    assert len(reads) == 1
    assert coverage == reader.read(actor, request)
    assert progress == reader.progress_reader.read(actor, progress.query)
    assert progress.processed_until == coverage.parts[-1].processed_until
    tomorrow = progress.day.end_at
    reader.clock = lambda: tomorrow
    boundary = request.model_copy(
        update={
            "query": request.query.model_copy(update={"end_at": tomorrow}),
            "daily_snapshot_ids": (uuid4(),),
        }
    )
    reads.clear()
    saved, new_day = reader.read_with_progress(actor, boundary)
    assert len(reads) == 1
    assert new_day.day.start_at == tomorrow and new_day.state == "not_started"
    assert len(saved.parts) == 1 and saved.parts[0].source == "saved_day"
    assert saved == reader.read(actor, boundary)
    assert len(reads) == 1


def test_current_period_never_skips_a_missing_capture_or_oversized_journal(fragments, monkeypatch):
    _, state, stream, initial, reader, request, actor, _, _ = setup(fragments)
    state.writer.record(POST, state.incoming)
    first = stream.advance(CONTEXT, incoming(initial))
    stream.advance(CONTEXT, incoming(first.state))
    with monkeypatch.context() as patch:
        patch.setattr("aris.modules.lyra.current_period_repo.MAX_CURRENT_JOURNAL_STEPS", 1)
        with pytest.raises(DomainError) as error:
            reader.read(actor, request)
        assert error.value.code == "DEPENDENCY_UNAVAILABLE"
    with monkeypatch.context() as patch:
        patch.setattr(CurrentPeriodCoverageRepository, "_fragment", lambda *args: None)
        with pytest.raises(DomainError) as error:
            reader.read(actor, request)
        assert error.value.code == "DEPENDENCY_UNAVAILABLE"
    assert reader.read(actor, request).own_verified_microseconds == 30_000_000


def test_own_totals_and_coverage_share_one_authorized_snapshot(fragments, monkeypatch):
    _, state, stream, initial, reader, request, actor, _, _ = setup(fragments)
    state.writer.record(POST, state.incoming)
    stream.advance(CONTEXT, incoming(initial))
    history = IndexedUsageHistoryService(reader.sessions, clock=reader.clock)
    query = UsageHistoryQuery(**request.query.model_dump(exclude={"owner_id"}))
    expected = history.model_totals(actor, query)
    anchored = request.model_copy(update={"ledger_anchor": expected.ledger})
    coverage, progress = reader.read_with_progress(actor, anchored)
    joined = CurrentPeriodCoverageService(
        reader.sessions, clock=reader.clock, totals_reader=history
    )
    original_totals, original_read = history.model_totals_in_transaction, joined._read
    transactions = []

    def track_totals(db, *args):
        transactions.append(db.get_transaction())
        return original_totals(db, *args)

    def track_coverage(db, *args):
        transactions.append(db.get_transaction())
        if db.get_bind().dialect.name == "postgresql":
            assert tuple(
                db.execute(
                    text(
                        "SELECT current_setting('transaction_isolation'), "
                        "current_setting('transaction_read_only'), "
                        "current_setting('transaction_timeout')::interval"
                    )
                ).one()
            ) == ("repeatable read", "on", timedelta(seconds=10))
        return original_read(db, *args)

    monkeypatch.setattr(history, "model_totals_in_transaction", track_totals)
    monkeypatch.setattr(joined, "_read", track_coverage)
    assert joined.read_with_totals(actor, request) == (expected, coverage, progress)
    assert len(transactions) == 2 and transactions[0] is transactions[1] is not None
    assert request.ledger_anchor is None
    # Live processing may already be ahead of the selected assessment time.
    assert progress.processed_until is not None
    cutoff = progress.processed_until - timedelta(seconds=1)
    past = request.model_copy(update={"query": request.query.model_copy(update={"end_at": cutoff})})
    older, clipped, live = joined.read_with_totals(actor, past)
    assert older.query.end_at == clipped.parts[-1].processed_until == cutoff
    assert live.processed_until == progress.processed_until
    with pytest.raises(DomainError) as error:
        joined.read_with_totals(actor, anchored)
    assert error.value.code == "CONFLICT"


@pytest.mark.parametrize("combined", ["progress", "totals", "separate"])
def test_current_period_rechecks_current_authority_after_reading_its_fixed_journal(
    fragments, monkeypatch, combined
):
    _, state, stream, initial, reader, request, actor, _, ids = setup(fragments)
    state.writer.record(POST, state.incoming)
    stream.advance(CONTEXT, incoming(initial))
    original = CurrentPeriodCoverageRepository.fragments

    def revoke(repo, value):
        result = original(repo, value)
        with reader.sessions.begin() as db:
            db.execute(delete(RoleBinding).where(RoleBinding.id == ids["binding"]))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(CurrentPeriodCoverageRepository, "fragments", revoke)
        with pytest.raises(DomainError) as error:
            if combined == "totals":
                reader.totals_reader = IndexedUsageHistoryService(
                    reader.sessions, clock=reader.clock
                )
                reader.read_with_totals(actor, request)
            elif combined == "progress":
                reader.read_with_progress(actor, request)
            else:
                reader.read(actor, request)
        assert error.value.code == "PERMISSION_DENIED"


def test_current_period_binds_session_evidence_and_keeps_unavailable_separate_from_zero(fragments):
    _, state, stream, initial, reader, request, actor, _, _ = setup(fragments)
    state.writer.record(POST, state.incoming)
    first = stream.advance(CONTEXT, incoming(initial))
    final = stream.advance(CONTEXT, incoming(first.state))
    selected = []

    def read_sessions(subject, query, **kwargs):
        selected.append((subject, query))
        assert kwargs["deadline"] > 0
        return DailySessionOccupancy(
            start_at=query.query.start_at,
            end_at=query.query.end_at,
            rule=SessionOccupancyRule(),
            adjacent_context_loaded=True,
            history_fingerprint="a" * 64,
            evidence_fingerprint="b" * 64,
            recorded_microseconds=30_000_000,
            unverified_gap_microseconds=0,
            retained_gaps=(),
        )

    reader.current_sessions = SimpleNamespace(read=read_sessions)
    result = reader.read(actor, request)
    assert selected[0][0] == actor
    assert selected[0][1].origin_fingerprint == final.state.position.fingerprint
    assert selected[0][1].query.end_at == final.state.position.covered_until
    assert result.verified_short_gaps_included
    assert result.own_verified_retained_gap_microseconds == 0
    assert result.own_verified_session_microseconds == 30_000_000
    assert result.session_evidence_state == "assessed" and not result.quota_usage_available
    assert result.parts[0].unverified_short_gap_microseconds == 0
    assert result.parts[0].session_boundary_uncertainty_gpu_microseconds == 0

    def incomplete_context(subject, query, **kwargs):
        return read_sessions(subject, query, **kwargs).model_copy(
            update={"adjacent_context_loaded": False, "unverified_gap_microseconds": 13_000_000}
        )

    reader.current_sessions = SimpleNamespace(read=incomplete_context)
    incomplete = reader.read(actor, request)
    assert incomplete.parts[0].unverified_short_gap_microseconds == 13_000_000
    assert incomplete.parts[0].session_boundary_uncertainty_gpu_microseconds == 120_000_000
    assert incomplete.session_evidence_state == "partial"

    def unavailable(*args, **kwargs):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Session source unavailable", 503)

    reader.current_sessions = SimpleNamespace(read=unavailable)
    partial = reader.read(actor, request)
    assert partial.own_verified_microseconds == result.own_verified_microseconds
    assert partial.own_verified_retained_gap_microseconds is None
    assert partial.own_verified_session_microseconds is None
    assert partial.session_evidence_state == "not_assessed"
    assert partial.parts[0].unverified_short_gap_microseconds is None
    assert partial.parts[0].session_boundary_uncertainty_gpu_microseconds is None

    def denied(*args, **kwargs):
        raise DomainError("PERMISSION_DENIED", "Current authority was revoked", 403)

    reader.current_sessions = SimpleNamespace(read=denied)
    with pytest.raises(DomainError) as error:
        reader.read(actor, request)
    assert error.value.code == "PERMISSION_DENIED"


def test_current_period_detects_late_ledger_corrections_without_scanning_raw_sources(fragments):
    from tests.test_ledger_segments import measurement
    from tests.test_ledger_window_reading import reverse

    capture, state, stream, initial, reader, request, actor, _, _ = setup(fragments)
    state.writer.record(POST, state.incoming)
    first_step = stream.advance(CONTEXT, incoming(initial))
    stream.advance(CONTEXT, incoming(first_step.state))
    with reader.sessions() as db:
        repo = UsageLedgerRepository(db)
        anchor = repo.head(request.query.node_id)
        original = repo.revision(request.query.node_id, anchor.revision)
    anchored = request.model_copy(update={"ledger_anchor": anchor})
    first = reader.read(actor, anchored)
    assert first.ledger_check.sources_unchanged and first.ledger_check.anchor_unchanged
    assert first.ledger_check.anchor == anchor and first.ledger_check.captures == 2
    assert first.ledger_check.checked_through == anchor

    # A new entry beginning exactly at the query's excluded right edge must not
    # invalidate earlier facts, even though the node's ledger head advances.
    service = SimpleNamespace(sessions=reader.sessions)
    _, later = measurement(
        service, original, anchor, capture.coverage.clock(), start=request.query.end_at
    )
    later_read = reader.read(actor, anchored)
    assert later_read.ledger_check.checked_through == later
    assert later_read.ledger_check.sources_unchanged and later_read.ledger_check.anchor_unchanged
    statements = []

    def no_raw_sources(conn, cursor, sql, *args):
        assert "agent_messages" not in sql.lower()
        statements.append(sql)

    reverse(service, original, later, capture.coverage.clock())
    engine = reader.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", no_raw_sources)
    try:
        changed = reader.read(actor, anchored)
    finally:
        event.remove(engine, "before_cursor_execute", no_raw_sources)
    assert not changed.ledger_check.sources_unchanged
    assert not changed.ledger_check.anchor_unchanged
    assert changed.own_verified_microseconds == first.own_verified_microseconds
    assert len(statements) < 30
    from aris.modules.lyra.captured_ledger_repo import CapturedLedgerRepository
    from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerWindow

    empty = CapturedLedgerWindow(
        gpu_uuid="GPU-a",
        start_at=request.query.end_at - timedelta(seconds=1),
        end_at=request.query.end_at,
        head=anchor,
    )
    affected = empty.model_copy(
        update={
            "start_at": original.details.measurement.start_at,
            "end_at": original.details.measurement.end_at,
        }
    )
    with reader.sessions() as db:
        checks = CapturedLedgerRepository(db)
        scope = request.configuration.gpu_uuids
        assert not checks.changed(request.query.node_id, scope, (empty,) * 128, later.revision + 1)
        assert checks.changed(
            request.query.node_id, scope, (*((empty,) * 128), affected), later.revision + 1
        )
        assert not checks.changed(request.query.node_id, scope, (affected,), anchor.revision)
        # Keep original positions across filtered captures and both batch sizes.
        skipped = affected.model_copy(
            update={"head": later.model_copy(update={"revision": later.revision + 1})}
        )
        windows = (skipped, *((empty,) * 512), affected, affected)
        statements.clear()
        event.listen(engine, "before_cursor_execute", no_raw_sources)
        try:
            assert checks.changed(request.query.node_id, scope, windows, later.revision + 1)
            assert checks.changed_windows(request.query.node_id, windows, later.revision + 1) == {
                513,
                514,
            }
        finally:
            event.remove(engine, "before_cursor_execute", no_raw_sources)
        assert len(statements) == (4 if engine.dialect.name == "postgresql" else 10)
        if engine.dialect.name == "postgresql":
            assert all("VALUES" in sql and "UNION ALL" not in sql for sql in statements)
    forged = anchored.model_copy(
        update={"ledger_anchor": anchor.model_copy(update={"fingerprint": "f" * 64})}
    )
    with pytest.raises(DomainError) as forged_anchor:
        reader.read(actor, forged)
    assert forged_anchor.value.code == "CONFLICT"


def test_public_quota_capture_keeps_one_head_and_rechecks_own_authority(fragments, monkeypatch):
    from aris.core.commands.budgets import transaction_budget
    from aris.modules.lyra.quota_capture_service import CurrentQuotaCaptureService

    _, state, stream, initial, reader, request, actor, _, ids = setup(fragments)
    state.writer.record(POST, state.incoming)
    one = stream.advance(CONTEXT, incoming(initial))
    stream.advance(CONTEXT, incoming(one.state))
    service = CurrentQuotaCaptureService(
        IndexedUsageHistoryService(reader.sessions, clock=reader.clock),
        reader,
        (request.configuration,),
        clock=reader.clock,
    )
    with reader.sessions.begin() as db:
        transaction_budget(db, 500, 1000, 12000)
        result = service.capture_in_transaction(db, actor, request)
        assert db.in_transaction()
        assert result.residency.recorded_microseconds == 30_000_000
        assert result.residency.owner_id == actor.actor_id
        assert (
            result.residency.ledger
            == result.coverage.ledger_check.checked_through
            == result.frozen_head
        )
        assert result.coverage.ledger_check.sources_unchanged
        assert result.fingerprint == result.content_fingerprint()
    with reader.sessions.begin() as db:
        with pytest.raises(DomainError) as supplied:
            service.capture_in_transaction(
                db, actor, request.model_copy(update={"ledger_anchor": result.frozen_head})
            )
        assert supplied.value.code == "CONFLICT"
    if reader.sessions.kw["bind"].dialect.name == "postgresql":
        original = reader.read

        def revoked(*args, **kwargs):
            value = original(*args, **kwargs)
            with reader.sessions.begin() as other:
                other.execute(delete(RoleBinding).where(RoleBinding.id == ids["binding"]))
            return value

        with reader.sessions.begin() as db, monkeypatch.context() as patch:
            transaction_budget(db, 500, 1000, 12000)
            patch.setattr(reader, "read", revoked)
            with pytest.raises(DomainError) as denied:
                service.capture_in_transaction(db, actor, request)
            assert denied.value.code == "PERMISSION_DENIED"


def test_quota_capture_holds_the_normal_writer_node_lock_until_caller_commit(fragments):
    import hashlib
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import text

    from aris.core.commands.budgets import transaction_budget
    from aris.modules.lyra.quota_capture_service import CurrentQuotaCaptureService
    from tests.test_usage_ledger import post_window

    _, state, stream, initial, reader, request, actor, _, _ = setup(fragments)
    engine = reader.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires the actual PostgreSQL ledger lock")
    state.writer.record(POST, state.incoming)
    one = stream.advance(CONTEXT, incoming(initial))
    stream.advance(CONTEXT, incoming(one.state))
    prior_time = reader.clock()
    next_post = post_window(state.ledger, start=120, seq=100)
    # The independently prepared derivation advances its authoritative fixture
    # clock; use that same data time when freezing the already committed head.
    state.ledger[2][2][5]["now"] = max(prior_time, state.ledger[0].clock())
    service = CurrentQuotaCaptureService(
        IndexedUsageHistoryService(reader.sessions, clock=reader.clock),
        reader,
        (request.configuration,),
        clock=reader.clock,
    )
    key = int.from_bytes(
        hashlib.sha256(b"aris.lyra.ledger.lock\x00node\x00node-a").digest()[:8], signed=True
    )
    attempted = Event()
    backend = {}

    def waiting_for_node(conn, cursor, sql, parameters, *args):
        selected = parameters.get("key") if isinstance(parameters, dict) else None
        if "pg_advisory_xact_lock" in sql and selected == key:
            backend["pid"] = conn.connection.driver_connection.info.backend_pid
            attempted.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with reader.sessions.begin() as db:
            transaction_budget(db, 500, 1000, 12000)
            captured = service.capture_in_transaction(db, actor, request)
            event.listen(engine, "before_cursor_execute", waiting_for_node)
            try:
                future = pool.submit(state.ledger[0].post, POST, next_post)
                assert attempted.wait(3)
                parent_pid = db.connection().connection.driver_connection.info.backend_pid
                blockers = []
                with reader.sessions() as observer:
                    for _ in range(30):
                        blockers = observer.scalar(text("SELECT pg_blocking_pids(:pid)"), backend)
                        if parent_pid in blockers:
                            break
                        time.sleep(0.01)
                assert parent_pid in blockers and not future.done()
            finally:
                event.remove(engine, "before_cursor_execute", waiting_for_node)
        posted = future.result(timeout=5)
        assert posted.head.revision > captured.frozen_head.revision
