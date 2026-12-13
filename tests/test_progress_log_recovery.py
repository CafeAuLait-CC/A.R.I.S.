"""Operator recovery keeps the original stopped scope and a finite linked history."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import ChildLogPolicy
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.contracts import DomainError
from aris.core.db import build_engine, commit_owned_transaction, session_factory
from aris.core.derived_log_schemas import DerivedLogPolicy
from aris.core.derived_log_service import DerivedLogMaintenance
from aris.core.progress_log_recovery import ACTION, MAX_RECOVERIES, ProgressLogRecovery
from aris.core.progress_log_schemas import ProgressLogScope


def owner(family):
    if family == "derived":
        return DerivedLogMaintenance(
            DerivedLogPolicy(
                primary_type="test.derived",
                primary_aggregate="test_record",
                anchor_type="test.accepted",
                anchor_aggregate="test_acceptance",
            ),
            lambda: (),
        )
    return ChildLogMaintenance(
        ChildLogPolicy(
            primary_type="test.child", parent_types=("test.parent",), context_fingerprint="a" * 64
        ),
        lambda: (),
    )


def base_scope(core):
    return ProgressLogScope(
        id=uuid4(),
        policy_fingerprint=core.policy.fingerprint,
        aggregate_id="node-a",
        through_version=32,
        before=datetime(2026, 11, 30, tzinfo=UTC),
        source_evidence_fingerprint="b" * 64,
    )


def stopped(db, core, scope):
    for attempt in range(1, 4):
        assert core.record_failure(db, scope, "RETRYABLE_DATABASE_ERROR") == attempt


@pytest.mark.parametrize("family", ["derived", "child"])
def test_recovery_preserves_failures_source_identity_and_finite_history(settings, family):
    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    core = owner(family)
    recovery = ProgressLogRecovery(core.failure_count, core.completed)
    base = current = base_scope(core)
    try:
        with sessions.begin() as db:
            with pytest.raises(DomainError, match="Only a stopped"):
                recovery.retry_in_transaction(db, base, base.id, base.fingerprint)
        for generation in range(MAX_RECOVERIES + 1):
            with sessions.begin() as db:
                assert recovery.current(db, base) == current
                stopped(db, core, current)
                old = {
                    row.id: (row.actor, row.action, row.target, row.request_id, dict(row.changes))
                    for row in db.scalars(select(AuditEntry))
                }
                with pytest.raises(DomainError, match="scope changed"):
                    recovery.retry_in_transaction(db, base, current.id, "0" * 64)
                if generation == MAX_RECOVERIES:
                    with pytest.raises(DomainError, match="reached its bound"):
                        recovery.retry_in_transaction(db, base, current.id, current.fingerprint)
                    break
                next_scope = recovery.retry_in_transaction(
                    db, base, current.id, current.fingerprint
                )
                assert next_scope.id != current.id and next_scope.fingerprint != current.fingerprint
                assert next_scope.model_dump(exclude={"id"}) == base.model_dump(exclude={"id"})
                assert core.failure_count(db, current) == 3
                assert core.failure_count(db, next_scope) == 0
                assert not core.completed(db, current)
                assert old == {
                    row.id: (row.actor, row.action, row.target, row.request_id, dict(row.changes))
                    for row in db.scalars(select(AuditEntry).where(AuditEntry.id.in_(old)))
                }
                current = next_scope
        with sessions.begin() as db:
            assert recovery.current(db, base) == current
            rows = list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))
            assert len(rows) == MAX_RECOVERIES
            assert all(
                set(row.changes)
                == {
                    "base_scope_fingerprint",
                    "previous_scope_fingerprint",
                    "scope_fingerprint",
                    "generation",
                }
                for row in rows
            )
            rows[0].changes = {**rows[0].changes, "previous_scope_fingerprint": "0" * 64}
            db.flush()
            with pytest.raises(DomainError, match="history differs"):
                recovery.current(db, base)
            db.rollback()
        with sessions.begin() as db:
            finished = base_scope(core)
            stopped(db, core, finished)
            core.complete(db, finished)
            with pytest.raises(DomainError, match="Only a stopped"):
                recovery.retry_in_transaction(db, finished, finished.id, finished.fingerprint)
    finally:
        engine.dispose()


def test_native_concurrent_recovery_and_interrupted_commit_leave_one_history(settings):
    engine = build_engine(settings.database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("Actual advisory serialization and interrupted commit")
    sessions = session_factory(engine)
    core = owner("child")
    recovery = ProgressLogRecovery(core.failure_count, core.completed)
    base = base_scope(core)
    try:
        with sessions.begin() as db:
            stopped(db, core, base)

        def retry(source, started=None):
            try:
                with sessions() as db:
                    if started is not None:
                        started.set()
                    current = recovery.retry_in_transaction(
                        db, source, source.id, source.fingerprint
                    )
                    commit_owned_transaction(db)
                    return current
            except DomainError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: retry(base), range(2)))
        assert sum(isinstance(r, ProgressLogScope) for r in results) == 1
        assert results.count("CONFLICT") == 1
        with sessions() as db:
            current = recovery.current(db, base)
            assert current != base and core.failure_count(db, base) == 3
            assert len(list(db.scalars(select(AuditEntry).where(AuditEntry.action == ACTION)))) == 1
        aborted = base_scope(core)
        with sessions.begin() as db:
            stopped(db, core, aborted)

        def interrupt_commit(conn):
            raise RuntimeError("Controlled recovery commit interruption")

        with sessions() as db:
            recovery.retry_in_transaction(db, aborted, aborted.id, aborted.fingerprint)
            event.listen(engine, "commit", interrupt_commit)
            try:
                with pytest.raises(RuntimeError, match="commit interruption"):
                    commit_owned_transaction(db)
            finally:
                event.remove(engine, "commit", interrupt_commit)
        with sessions() as db:
            assert recovery.current(db, aborted) == aborted
            assert core.failure_count(db, aborted) == 3
        closing = base_scope(core)
        with sessions.begin() as db:
            stopped(db, core, closing)
        with sessions() as writing, ThreadPoolExecutor(max_workers=1) as pool:
            assert recovery.current(writing, closing, lock=True) == closing
            started = Event()
            future = pool.submit(retry, closing, started)
            assert started.wait(1)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.05)
            core.complete(writing, closing)
            commit_owned_transaction(writing)
            assert future.result(timeout=3) == "CONFLICT"
        with sessions() as db:
            assert recovery.current(db, closing) == closing
            assert core.completed(db, closing) and core.failure_count(db, closing) == 3
    finally:
        engine.dispose()
