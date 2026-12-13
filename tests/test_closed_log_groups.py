"""Upper-bound Core group references; domain authorization is tested with real producers."""

from datetime import UTC, datetime, timedelta
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError

from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import ChildLogFact
from aris.core.closed_log_service import (
    ACTION,
    ClosedLogGroup,
    ClosedLogMaintenance,
    ClosedLogPolicy,
)
from aris.core.contracts import DomainError
from aris.core.db import build_engine, session_factory
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.log_expiry_repo import LogExpiryRepository, event_snapshot
from aris.core.progress_log_repo import audit_snapshot
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.relay.models import EventPublication


@pytest.mark.parametrize("count", [513, 4096])
def test_group_reference_boundary_preserves_last_page_and_constant_round_trips(
    settings, count, record_property
):
    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    at = datetime.now(UTC) - timedelta(days=2)
    policy = ClosedLogPolicy(event_types=("test.completed",), context_fingerprint="0" * 64)
    scope = ProgressLogScope(
        id=uuid4(),
        policy_fingerprint=policy.fingerprint,
        aggregate_id="node-a",
        through_version=count,
        before=datetime.now(UTC),
        source_evidence_fingerprint="1" * 64,
    )
    facts = []
    with sessions.begin() as db:
        for version in range(1, count + 1):
            id, audit = str(uuid4()), str(uuid4())
            source = DomainEvent(
                event_id=id,
                event_type="test.completed",
                event_version=1,
                aggregate_type="closed_test",
                aggregate_id="closed",
                aggregate_version=version,
                occurred_at=at,
                recorded_at=at,
                actor="test-owner",
                correlation_id="test-source",
                causation_id=str(facts[-1].event.event_id) if facts else str(uuid4()),
                payload={"version": version},
            )
            history = AuditEntry(
                id=audit,
                actor="test-owner",
                action="test.completed",
                target="closed",
                request_id="test-source",
                recorded_at=at,
                changes={"version": version},
            )
            db.add(source)
            db.flush()
            db.add_all([history, OutboxEntry(event_id=id, created_at=at)])
            facts.append(ChildLogFact(event=event_snapshot(source), audit=audit_snapshot(history)))
    group = ClosedLogGroup(key="closed", facts=tuple(facts), dependent_aggregate_ids=("closed",))
    original_fingerprint = group.fingerprint
    core = ClosedLogMaintenance(policy, lambda: ())
    with pytest.raises(DomainError):
        with sessions.begin() as db:
            db.add(
                EventPublication(
                    event_id=str(group.facts[-1].event.event_id),
                    event_fingerprint="2" * 64,
                    registry_fingerprint="3" * 64,
                    subscriber_count=1,
                    created_at=at,
                )
            )
            db.flush()
            core.expire(db, scope, group)

    def assert_original_rows():
        with sessions() as db:
            for model in (DomainEvent, OutboxEntry, AuditEntry):
                assert db.scalar(select(func.count()).select_from(model)) == count
            assert set(db.scalars(select(DomainEvent.event_id))) == {
                str(f.event.event_id) for f in group.facts
            }

    with sessions() as db:
        for size in (0, -1, 4097):
            with pytest.raises(ValueError):
                LogExpiryRepository(db).delete((), (), event_batch_size=size)
    deletions = 0

    def interrupt_later(conn, cursor, statement, parameters, *unused):
        nonlocal deletions
        if statement.lower().startswith("delete from domain_events"):
            deletions += 1
            assert len(parameters) <= 512
            if deletions == 2:
                raise DomainError("RETRYABLE_DATABASE_ERROR", "Later statement interrupted", 503)

    event.listen(engine, "before_cursor_execute", interrupt_later)
    try:
        with pytest.raises(DomainError):
            with sessions.begin() as db:
                core.expire(db, scope, group)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt_later)
    assert deletions == 2
    assert_original_rows()
    # The last chunk's previously unknown FK must undo earlier event chunks
    # and every Outbox deletion, without saving a group receipt.
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE late_closed_group_pin (id varchar PRIMARY KEY, "
                "event_id varchar NOT NULL REFERENCES domain_events(event_id))"
            )
        )
        conn.execute(
            text("INSERT INTO late_closed_group_pin VALUES ('last',:id)"),
            {"id": str(group.facts[-1].event.event_id)},
        )
    with pytest.raises(IntegrityError):
        with sessions.begin() as db:
            core.expire(db, scope, group)
    assert_original_rows()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE late_closed_group_pin"))
    statements = []
    event_chunk_widths = []

    def delayed(conn, cursor, statement, parameters, *unused):
        statements.append(statement.split(None, 1)[0])
        if statement.lower().startswith("delete from domain_events"):
            event_chunk_widths.append(len(parameters))
        if count == 4096:
            sleep(0.1)

    started = monotonic()
    event.listen(engine, "before_cursor_execute", delayed)
    try:
        with sessions.begin() as db:
            assert core.expire(db, scope, group) == count
    finally:
        event.remove(engine, "before_cursor_execute", delayed)
    elapsed = monotonic() - started
    assert len(statements) <= 24, statements
    assert event_chunk_widths == [512] * (count // 512) + ([count % 512] if count % 512 else [])
    if count == 4096:
        assert elapsed < 10, elapsed
    with sessions() as db:
        assert not db.scalar(select(DomainEvent.event_id).limit(1))
        rows = list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))
        assert len(rows) == 1 and rows[0].changes["events"] == count
        assert rows[0].changes["target_fingerprint"] == original_fingerprint
    record_property("whole_group_pairs", count)
    record_property("writer_sql_count", len(statements))
    record_property("writer_seconds", elapsed)
    engine.dispose()
