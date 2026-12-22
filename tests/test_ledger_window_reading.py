from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from aris.core.contracts import DomainError
from aris.modules.lyra import ledger_segment_decode
from aris.modules.lyra.ledger_plan import MeasuredWindow
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import (
    ReversedMeasurement,
    UsageLedgerHead,
    make_ledger_entry,
)
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.ledger_segment_service import LedgerSegmentService
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from tests.test_ledger_segments import (
    CONTEXT,
    admin_state,
    derivations,
    fixture,
    history_state,
    ledger,
    measurement,
    raw_append,
    request,
    segment_count,
)

__all__ = ["admin_state", "derivations", "history_state", "ledger"]


def window(first, *, head=None, owner_id=None):
    value = first.details.measurement
    return LedgerWindowQuery(
        node_id=first.node_id,
        start_at=value.start_at + timedelta(seconds=5),
        end_at=value.end_at - timedelta(seconds=5),
        owner_id=owner_id,
        snapshot=head,
    )


def reader(service, now):
    return LedgerWindowReader(service.sessions, service.configuration, clock=lambda: now)


def reverse(service, first, head, now):
    reversal = make_ledger_entry(
        id=uuid4(),
        event_id=uuid4(),
        node_id=head.node_id,
        revision=head.revision + 1,
        previous_fingerprint=head.fingerprint,
        actor="system:lyra",
        request_id="fixture-ledger-window",
        recorded_at=now,
        details=ReversedMeasurement(
            measurement=MeasuredWindow.model_validate(
                first.details.measurement.model_dump(include=set(MeasuredWindow.model_fields))
            ),
            target_id=first.id,
            target_fingerprint=first.fingerprint,
            reason="fixture late reversal",
        ),
    )
    return reversal, raw_append(service, reversal, head)


def test_short_original_tail_read_is_read_only_and_details_are_exact_members(ledger):
    service, first, now = fixture(ledger)
    values = []

    def executed(connection, cursor, statement, parameters, context, executemany):
        values.append(statement.lstrip().split()[0].upper())

    engine = service.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", executed)
    try:
        reads = reader(service, now)
        result = reads.read(window(first))
        assert result.anchor is None and result.segments == ()
        assert [entry.entry_id for entry in result.active] == [first.id]
        assert not result.quota_usage_available and result.reversals == ()
        with service.sessions() as db:
            assert reads.originals_in_transaction(db, result, result.active) == (first,)
            with pytest.raises(DomainError, match="differs"):
                reads.originals_in_transaction(
                    db, result, (result.active[0].model_copy(update={"entry_id": uuid4()}),)
                )
    finally:
        event.remove(engine, "before_cursor_execute", executed)
    assert not {"INSERT", "UPDATE", "DELETE", "TRUNCATE"}.intersection(values)
    assert segment_count(service) == 0
    own = reads.read(window(first, owner_id=first.details.measurement.owner_id))
    other = reads.read(window(first, owner_id=uuid4()))
    assert own.active == result.active and not other.entries and not other.active
    assert own.fingerprint != other.fingerprint


def test_current_head_reuses_only_the_exact_verified_recording_time(ledger, monkeypatch):
    service, first, now = fixture(ledger)
    reads = reader(service, now)
    expected = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    original = UsageLedgerRepository.require_head
    checks = []

    def checked(repo, head, **kwargs):
        checks.append(head)
        return original(repo, head, **kwargs)

    monkeypatch.setattr(UsageLedgerRepository, "require_head", checked)
    with service.sessions() as db:
        assert UsageLedgerRepository(db).head_point(first.node_id) == (expected, first.recorded_at)
    assert reads.read(window(first)).head == expected
    assert reads.read(window(first, head=expected)).head == expected
    with pytest.raises(DomainError, match="exceeds its data time"):
        reads.read(window(first), read_at=first.recorded_at - timedelta(microseconds=1))
    assert not checks
    wrong = expected.model_copy(update={"fingerprint": "0" * 64})
    with pytest.raises(DomainError, match="different content"):
        reads.read(window(first, head=wrong))
    assert checks == [wrong]


def test_index_behind_is_explicit_and_fixed_old_or_origin_heads_still_read(ledger):
    original, first, now = fixture(ledger)
    config = original.configuration.model_copy(update={"max_entries": 2})
    service = LedgerSegmentService(original.sessions, configuration=config, clock=lambda: now)
    one = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    _, two = measurement(service, first, one, now)
    _, three = measurement(service, first, two, now)
    reads = reader(service, now)
    with pytest.raises(DomainError) as error:
        reads.read(window(first))
    assert error.value.code == "LEDGER_INDEX_BEHIND" and segment_count(service) == 0
    old = reads.read(window(first, head=one))
    assert len(old.active) == 1
    origin = UsageLedgerHead(node_id=first.node_id, revision=0)
    assert reads.read(window(first, head=origin)).entries == ()
    indexed = service.capture(CONTEXT, request(service, two))
    result = reads.read(window(first, head=three))
    assert result.head == three and result.anchor == indexed.reference()
    assert result.active == old.active
    # An old head can lie inside a later verified segment without including its later entries.
    again = reads.read(window(first, head=one))
    assert again.active == old.active and again.fingerprint == old.fingerprint
    for invalid in (
        one.model_copy(update={"fingerprint": "f" * 64}),
        three.model_copy(update={"revision": 4}),
    ):
        with pytest.raises(DomainError) as error:
            reads.read(window(first, head=invalid))
        assert error.value.code == "CONFLICT"


def test_semantic_result_survives_index_growth_after_original_data_read_time(ledger):
    service, first, data_at = fixture(ledger)
    head = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    before = reader(service, data_at).read(window(first, head=head), read_at=data_at)
    verified_at = data_at + timedelta(hours=1)
    indexing = LedgerSegmentService(
        service.sessions, configuration=service.configuration, clock=lambda: verified_at
    )
    proof = indexing.capture(CONTEXT, request(indexing, head))
    later_reader = reader(indexing, verified_at)
    after = later_reader.read(window(first, head=head), read_at=data_at)
    assert after.anchor == proof.reference() and after.verified_at > after.read_at
    assert after.entries == before.entries and after.fingerprint == before.fingerprint
    _, grown = measurement(indexing, first, head, verified_at)
    with pytest.raises(DomainError) as error:
        later_reader.read(window(first, head=grown), read_at=data_at)
    assert error.value.code == "VALIDATION_ERROR"
    assert (
        later_reader.read(window(first, head=head), read_at=data_at).fingerprint
        == before.fingerprint
    )


def test_latest_and_covering_read_full_verified_segment_once_per_lookup(ledger):
    service, first, _ = fixture(ledger)
    head = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    service.capture(CONTEXT, request(service, head))
    engine = service.sessions.kw["bind"]
    statements = []

    def executed(_db, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    with service.sessions() as db:
        repo = LedgerSegmentRepository(db)
        event.listen(engine, "before_cursor_execute", executed)
        try:
            segment = repo.latest(first.node_id)
            assert segment is not None and segment.request.target == head
            assert repo.covering(first.node_id, 1) == segment
            assert repo.covering(first.node_id, 2) is None
            assert repo.latest(first.node_id) == segment
        finally:
            event.remove(engine, "before_cursor_execute", executed)
    assert len(statements) == 4
    assert all("canonical_segment" in statement for statement in statements)


def test_verified_segments_reuse_only_the_same_read_only_database_snapshot(ledger, monkeypatch):
    service, first, data_at = fixture(ledger)
    engine = service.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL repeatable read-only snapshots")
    head = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    service.capture(CONTEXT, request(service, head))
    reads = reader(service, data_at + timedelta(hours=1))
    statements = []

    def executed(conn, cursor, statement, *args):
        statements.append(statement)

    monkeypatch.setattr(ledger_segment_decode, "MAX_SNAPSHOT_QUERIES", 1)
    event.listen(engine, "before_cursor_execute", executed)
    try:
        with service.sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            with ledger_segment_decode.segment_decoding_scope(db, reuse_queries=True):
                repo = LedgerSegmentRepository(db)
                original = repo.latest(first.node_id)
                assert original is not None
                before = len(statements)
                assert repo.latest(first.node_id) is original
                assert repo.get(original.request.id) is original
                assert len(statements) == before
                repo.covering(first.node_id, 1)
                before = len(statements)
                assert repo.covering(first.node_id, 1) is original
                assert len(statements) > before  # Unretained query keys still reach SQL.
                own = reads.read_in_transaction(db, window(first, head=head), read_at=data_at)
                other = reads.read_in_transaction(
                    db, window(first, head=head, owner_id=uuid4()), read_at=data_at
                )
                assert own.active and not other.entries and own.fingerprint != other.fingerprint
                ledger_repo = UsageLedgerRepository(db)
                before = len(statements)
                assert ledger_repo.head(first.node_id) == head
                assert len(statements) == before
                with pytest.raises(DomainError, match="budget exceeded"):
                    reads.read_in_transaction(db, window(first, head=head), deadline=0)
                _, changed = reverse(service, first, head, data_at + timedelta(minutes=1))
                assert repo.latest(first.node_id) is original
                assert ledger_repo.head(first.node_id) == head
                db.commit()
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                before = len(statements)
                assert repo.latest(first.node_id) is not original
                assert len(statements) > before
                assert ledger_repo.head(first.node_id) == changed
        current = reads.read(window(first, head=changed))
        assert not current.active and len(current.reversals) == 1
        with service.sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ WRITE"))
            with pytest.raises(ValueError, match="read-only repeatable"):
                with ledger_segment_decode.segment_decoding_scope(db, reuse_queries=True):
                    pytest.fail("Read-write transaction reused SQL results")
        monkeypatch.setattr(ledger_segment_decode, "MAX_LEDGER_WINDOW_SEGMENT_BYTES", 0)
        with service.sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            with ledger_segment_decode.segment_decoding_scope(db, reuse_queries=True):
                repo = LedgerSegmentRepository(db)
                uncached = repo.latest(first.node_id)
                before = len(statements)
                assert repo.latest(first.node_id) is not uncached
                assert len(statements) > before
    finally:
        event.remove(engine, "before_cursor_execute", executed)


def test_late_reversal_selects_original_usage_window_and_preserves_old_head(ledger):
    service, first, now = fixture(ledger)
    original = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    proof = service.capture(CONTEXT, request(service, original))
    reads = reader(service, now)
    old = reads.read(window(first, head=original))
    reversal, changed = reverse(service, first, original, now)
    new = reads.read(window(first, head=changed))
    assert not new.active and [value.entry_id for value in new.reversals] == [reversal.id]
    assert new.fingerprint != old.fingerprint
    service.capture(CONTEXT, request(service, changed, proof))
    indexed = reads.read(window(first, head=changed))
    assert indexed.entries == new.entries and indexed.fingerprint == new.fingerprint
    assert reads.read(window(first, head=original)).fingerprint == old.fingerprint
    outside = window(first).model_copy(
        update={"start_at": first.details.measurement.end_at, "end_at": now}
    )
    assert reads.read(outside).entries == ()


def test_overlapping_original_short_tail_is_rejected_before_partial_statistics(ledger):
    service, first, now = fixture(ledger)
    head = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    service.capture(CONTEXT, request(service, head))
    measurement(
        service, first, head, now, start=first.details.measurement.start_at + timedelta(seconds=5)
    )
    with pytest.raises(DomainError) as error:
        reader(service, now).read(window(first))
    assert error.value.code == "DEPENDENCY_UNAVAILABLE"


def test_live_query_can_see_a_commit_and_index_completed_after_the_request_started(ledger):
    service, first, started = fixture(ledger)
    original = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    committed = started + timedelta(seconds=1)
    indexing = LedgerSegmentService(
        service.sessions, configuration=service.configuration, clock=lambda: committed
    )
    _, grown = measurement(indexing, first, original, committed)
    indexing.capture(CONTEXT, request(indexing, grown))
    ticks = iter((started, committed + timedelta(seconds=1), committed + timedelta(seconds=2)))
    reads = LedgerWindowReader(service.sessions, service.configuration, clock=lambda: next(ticks))
    result = reads.read(window(first))
    assert result.head == grown and result.read_at >= committed
    assert len(result.active) == 1 and result.verified_at >= result.read_at
    # A deliberately fixed historical data cutoff still excludes that later business commit.
    with pytest.raises(DomainError) as error:
        reader(indexing, committed + timedelta(seconds=3)).read(window(first), read_at=started)
    assert error.value.code == "VALIDATION_ERROR"


def test_ledger_page_reads_have_one_budgeted_query_and_reject_oversized_sources(ledger):
    service, first, now = fixture(ledger)
    head = UsageLedgerHead(node_id=first.node_id, revision=1, fingerprint=first.fingerprint)
    stored = service.capture(CONTEXT, request(service, head))
    engine = service.sessions.kw["bind"]
    statements = []

    def executed(_db, _cursor, statement, *_args):
        statements.append(statement)

    with service.sessions() as db:
        repo = LedgerSegmentRepository(db)

        def page(start, *, limit=1, size=262144):
            return tuple(
                repo.intersecting(
                    first.node_id,
                    1,
                    start,
                    now,
                    configuration_fingerprint=service.configuration.fingerprint,
                    max_segments=limit,
                    max_bytes=size,
                )
            )

        start = first.details.measurement.start_at
        event.listen(engine, "before_cursor_execute", executed)
        try:
            assert page(start) == (stored,)
            assert page(first.details.measurement.end_at) == ()
            entries, used = repo.entries(first.node_id, 1, 1)
            assert entries == (first,) and used > 0
            assert repo.targets((first.id,), used) == entries
            assert len(statements) == 4
            for values in ({"limit": 0}, {"size": 1}):
                with pytest.raises(DomainError) as oversized:
                    page(start, **values)
                assert oversized.value.code == "USAGE_REPORT_TOO_LARGE"
            with pytest.raises(DomainError) as oversized:
                repo.targets((first.id,), used - 1)
            assert oversized.value.code == "LEDGER_SEGMENT_TOO_LARGE"
            with pytest.raises(DomainError, match="inconsistent"):
                repo.entries(first.node_id, 1, 2)
            assert len(statements) == 8
        finally:
            event.remove(engine, "before_cursor_execute", executed)
