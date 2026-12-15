"""Closed source weeks retain aggregates and a header, not per-entry archives."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.closed_ledger_retention import authoritative_closed_days
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.time import natural_week_start_utc, utc
from aris.modules.lyra.closed_ledger_models import (
    ClosedLedgerBoundaryRow,
    ClosedLedgerDeletionRow,
    ClosedLedgerWorkRow,
)
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.closed_ledger_service import ClosedLedgerMaintenance
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, UsagePostingContext, canonical_ledger
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.ledger_segment_schemas import ledger_read_configuration
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from aris.modules.lyra.models import (
    LedgerSegmentRow,
    UsageLedgerClaim,
    UsageLedgerEntryRow,
    UsageLedgerOperationRow,
    UsageRecordingJobRow,
)
from aris.modules.lyra.recording_job_schemas import recording_request_adapter
from aris.modules.lyra.recording_order_repo import RecordingReceiptOrderRepository
from aris.modules.lyra.retention_ledger_sources import changed_retention_days
from aris.modules.lyra.window_schemas import UsageWindowQuery
from tests.test_daily_aggregate_retirement import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    ready,
    source_weekly_recording,
    verified_week,
)
from tests.test_ledger_operation_retirement import append_future_sampling
from tests.test_retention_ledger_sources import DaySource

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


def prepared_closed(verified_week):
    schedules, definition, incoming, clock, aggregates = ready(verified_week)
    assert aggregates.discover() == 1
    for _ in range(9):
        result = aggregates.run_once()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Real daily aggregation did not complete")
    service = ClosedLedgerMaintenance(
        schedules.sessions,
        tuple(aggregates.plans.values()),
        {
            definition.id: ActorContext(
                actor_id=definition.calendar.owner_id, request_id="closed-test"
            )
        },
        enabled=True,
        clock=schedules.clock,
        authoritative_days=lambda db, proof: authoritative_closed_days(
            db, schedules, definition, proof
        ),
    )
    return schedules, definition, clock, service


def test_real_week_full_rows_exit_with_retained_head_and_summary_alternative(
    verified_week, monkeypatch
):
    schedules, definition, clock, service = prepared_closed(verified_week)
    with schedules.sessions() as db:
        head = UsageLedgerRepository(db).head("node-a")
        receipt_order = RecordingReceiptOrderRepository(db).head("node-a")
        count = db.scalar(select(func.count()).select_from(UsageLedgerEntryRow))
        old_request = recording_request_adapter.validate_json(
            db.scalar(select(UsageRecordingJobRow.canonical_request).limit(1))
        )
    assert count and receipt_order
    assert service.discover() == 1
    statements = []
    engine = schedules.sessions.kw["bind"]

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        for _ in range(12):
            result = service.step()
            assert result["state"] in {"ready", "completed"}, result
            if result["state"] == "completed":
                break
        else:
            pytest.fail("Bounded ledger prefix did not finish")
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)
    entry_deletes = [s for s in statements if s.startswith("DELETE FROM usage_ledger_entries ")]
    assert count > 1 and len(entry_deletes) == 1 and " IN (" in entry_deletes[0]
    if engine.dialect.name == "postgresql":
        operation_gates = [s for s in statements if "pg_advisory_xact_lock(ordered.key)" in s]
        assert len(operation_gates) == 1
    assert service.next_due_at() is None and service.step()["state"] == "idle"
    with schedules.sessions() as db:
        repo = UsageLedgerRepository(db)
        assert repo.head("node-a") == head and repo.prefix(head) == ()
        for model in (
            UsageLedgerEntryRow,
            UsageLedgerOperationRow,
            UsageLedgerClaim,
            ClosedLedgerDeletionRow,
        ):
            assert db.scalar(select(func.count()).select_from(model)) == 0
        boundary = ClosedLedgerRepository(db).boundary("node-a")
        assert boundary is not None and boundary.segment.head == head
        closed = ClosedLedgerRepository(db)
        assert closed.retained_report_boundary("node-a", boundary.sealed_before) == boundary
        row = db.get(ClosedLedgerBoundaryRow, "node-a")
        source_work = db.get(ClosedLedgerWorkRow, row.work_id)
        segment = db.get(LedgerSegmentRow, row.segment_id)
        for read_boundary in (
            lambda: closed.boundary("node-a"),
            lambda: closed.retained_report_boundary("node-a", boundary.sealed_before),
        ):
            # Held ORM instances must be refreshed by the one joined SELECT;
            # unflushed local metadata cannot replace the committed proof.
            row.fingerprint = "f" * 64
            source_work.canonical_proof = "{}"
            segment.fingerprint = "e" * 64
            statements.clear()
            event.listen(engine, "before_cursor_execute", record_sql)
            try:
                with db.no_autoflush:
                    assert read_boundary() == boundary
            finally:
                event.remove(engine, "before_cursor_execute", record_sql)
            assert len(statements) == 1 and statements[0].startswith("SELECT")
        for work_input, segment_input in ((None, segment), (source_work, None)):
            with pytest.raises(DomainError) as incomplete:
                closed._verified_boundary(row, work_input, segment_input)
            assert incomplete.value.code == "DEPENDENCY_UNAVAILABLE"
        with pytest.raises(DomainError) as old_window:
            closed.retained_report_boundary("node-a", boundary.sealed_before - timedelta(seconds=1))
        assert old_window.value.status == 410
        assert RecordingReceiptOrderRepository(db).head("node-a") == receipt_order
        assert LedgerSegmentRepository(db).reference(boundary.segment.id) == boundary.segment
        with pytest.raises(DomainError) as expired:
            LedgerSegmentRepository(db).get(boundary.segment.id)
        assert expired.value.code == "USAGE_DETAIL_EXPIRED" and expired.value.status == 410
        work = db.scalar(select(ClosedLedgerWorkRow))
        assert work is not None and work.state == "completed" and work.retired_entries == count
    reader = LedgerWindowReader(
        schedules.sessions, ledger_read_configuration("node-a"), clock=schedules.clock
    )
    current_end = schedules.clock()
    current = reader.read(
        LedgerWindowQuery(
            node_id="node-a", start_at=current_end - timedelta(seconds=30), end_at=current_end
        )
    )
    assert current.head == head and current.entries == ()
    with pytest.raises(DomainError) as expired:
        reader.read(
            LedgerWindowQuery(
                node_id="node-a",
                start_at=current_end - timedelta(days=15),
                end_at=current_end - timedelta(days=14),
            )
        )
    assert expired.value.status == 410

    # A duplicate old source job is rejected; it cannot resurrect retired detail
    # or strand the normal pump on an endlessly retried old request.
    jobs = verified_week[4].pump.jobs
    with pytest.raises(DomainError) as denied:
        jobs.enqueue(UsagePostingContext(request_id="old-after-closed"), old_request)
    assert denied.value.status in {404, 409, 410} and denied.value.code not in {
        "DEPENDENCY_UNAVAILABLE"
    }
    posted_head = append_future_sampling(
        schedules, definition, clock, verified_week[4], verified_week[6], monkeypatch
    )
    assert posted_head.revision > head.revision
    with schedules.sessions() as db:
        assert (
            len(UsageLedgerRepository(db).prefix(posted_head))
            == posted_head.revision - head.revision
        )
        day = boundary.sealed_before.date()
        query = UsageWindowQuery(
            node_id=head.node_id,
            start_at=boundary.sealed_before,
            end_at=boundary.sealed_before + timedelta(days=1),
        )
        gpu = definition.configuration.gpu_uuids[0]
        selected_day = DaySource(query, head, (gpu,))
        expected_changes = changed_retention_days(db, head.node_id, {day: selected_day})
        empty_head = UsageLedgerHead(node_id=head.node_id, revision=0)
        assert (
            changed_retention_days(db, head.node_id, {day: DaySource(query, empty_head, (gpu,))})
            == expected_changes
        )
        wrong = head.model_copy(update={"fingerprint": "0" * 64})
        prior_query = query.model_copy(
            update={"start_at": query.start_at - timedelta(days=1), "end_at": query.start_at}
        )
        for selected in (
            DaySource(query, wrong, (gpu,)),
            DaySource(prior_query, empty_head, (gpu,)),
        ):
            with pytest.raises(DomainError) as expired:
                changed_retention_days(db, head.node_id, {selected.query.start_at.date(): selected})
            assert expired.value.code == "USAGE_DETAIL_EXPIRED"
        order = RecordingReceiptOrderRepository(db)
        assert order.head("node-a") > receipt_order
        assert not tuple(
            db.scalars(
                select(UsageLedgerOperationRow.id).where(
                    order.membership("stable", UsageLedgerOperationRow.id, "node-a", receipt_order)
                )
            )
        )


@pytest.mark.parametrize("database_state", ["57014", "55P03"])
def test_database_rejects_wrong_source_fake_freeze_future_cutoff_and_atomic_failure(
    verified_week, monkeypatch, database_state
):
    schedules, definition, clock, service = prepared_closed(verified_week)
    assert service.discover() == 1
    with schedules.sessions() as db:
        original = db.scalar(select(ClosedLedgerWorkRow))
        id = UUID(original.work_id)
        original_count = db.scalar(select(func.count()).select_from(UsageLedgerEntryRow))
    # Ready-source mutation, cross-node proof, future protection and a fake four-field
    # freeze are rejected by real migrated SQL, independent of Python validation.
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        row = db.get(ClosedLedgerWorkRow, str(id))
        proof = json.loads(row.canonical_proof)
        proof["plan"]["source"]["node_id"] = "other-node"
        row.node_id, row.canonical_proof = "other-node", json.dumps(proof)
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        db.execute(
            update(ClosedLedgerWorkRow).values(
                protected_since=datetime.now(UTC) + timedelta(days=8)
            )
        )
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        row = db.get(ClosedLedgerWorkRow, str(id))
        fake = {
            "fingerprint": "f" * 64,
            "node_id": row.node_id,
            "work_id": row.work_id,
            "daily_proof_fingerprint": row.proof_fingerprint,
        }
        row.state, row.transient_guard = "running", 1
        row.source_proof_fingerprint, row.canonical_source_proof = "f" * 64, json.dumps(fake)
    # A correct running proof still cannot commit without completing the atomic
    # operation: its deferred guard points to a table that cannot contain a row.
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        row = db.get(ClosedLedgerWorkRow, str(id))
        proof = service.verifier.verify_in_transaction(db, id)
        source = service._source_proof(db, proof)
        row.state, row.transient_guard = "running", 1
        row.source_proof_fingerprint, row.canonical_source_proof = (
            source.fingerprint,
            canonical_ledger(source),
        )
    from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository

    original_delete = ClosedLedgerRepository.delete_members

    class FixtureQueryCanceled(Exception):
        sqlstate = database_state

    def fail_after_actual_delete(self, name, members):
        original_delete(self, name, members)
        if name == "usage_ledger_entries":
            with pytest.raises(DomainError) as mismatch:
                original_delete(self, name, members)
            assert mismatch.value.code == "DEPENDENCY_UNAVAILABLE"
            raise DBAPIError(
                "DELETE FROM private_fixture WHERE credential=:credential",
                {"credential": "private-fixture-credential"},
                FixtureQueryCanceled("private-fixture-exception-message"),
            )

    with monkeypatch.context() as patch:
        patch.setattr(ClosedLedgerRepository, "delete_members", fail_after_actual_delete)
        for attempt in range(3):
            result = service.step()
            assert result["state"] == ("failed" if attempt == 2 else "waiting"), result
            import hashlib

            diagnostic = result["diagnostic"]
            assert diagnostic["stage"] == "delete:usage_ledger_entries"
            assert diagnostic["sqlstate"] == database_state
            assert diagnostic["error_class"] == "FixtureQueryCanceled"
            assert (
                diagnostic["statement_sha256"]
                == hashlib.sha256(
                    b"DELETE FROM private_fixture WHERE credential=:credential"
                ).hexdigest()
            )
            assert diagnostic["elapsed_ms"] >= diagnostic["stage_elapsed_ms"] >= 0
            assert "private_fixture" not in json.dumps(result)
            assert "private-fixture" not in json.dumps(result)
            with schedules.sessions() as db:
                assert (
                    db.scalar(select(func.count()).select_from(UsageLedgerEntryRow))
                    == original_count
                )
                assert db.scalar(select(func.count()).select_from(ClosedLedgerDeletionRow)) == 0
                assert ClosedLedgerRepository(db).boundary("node-a") is None
            if attempt < 2:
                assert service.next_due_at() == clock["now"] + timedelta(seconds=30)
                assert service.step()["state"] == "idle"
                clock["now"] += timedelta(seconds=30)
    assert service.next_due_at() is None and service.failed_count() == 1
    with schedules.sessions() as db:
        stamp = utc(db.get(ClosedLedgerWorkRow, str(id)).updated_at)
    with pytest.raises(DomainError):
        service.retry(id, stamp - timedelta(microseconds=1))
    service.retry(id, stamp)
    assert service.step()["state"] == "ready"
    assert service.step()["state"] == "completed"


def test_closed_migration_empty_roundtrip(database_url, monkeypatch):
    from aris.core.db import build_engine

    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    command.upgrade(Config("alembic.ini"), "0087")
    engine = build_engine(database_url)
    try:
        with engine.connect() as db:
            original = (
                db.scalar(
                    text("SELECT pg_get_functiondef('aris_closed_auth_insert()'::regprocedure)")
                )
                if engine.dialect.name == "postgresql"
                else db.scalar(
                    text("SELECT sql FROM sqlite_master WHERE name='closed_auth_insert'")
                )
            )
        command.upgrade(Config("alembic.ini"), "0088")
        command.upgrade(Config("alembic.ini"), "0088")
        with engine.connect() as db:
            current = (
                db.scalar(
                    text("SELECT pg_get_functiondef('aris_closed_auth_insert()'::regprocedure)")
                )
                if engine.dialect.name == "postgresql"
                else db.scalar(
                    text("SELECT sql FROM sqlite_master WHERE name='closed_auth_insert'")
                )
            )
            expected = original
            if engine.dialect.name == "postgresql":
                for alias in ("o", "retained"):
                    expected = expected.replace(
                        f"({alias}.canonical_request::jsonb#>>'{{derivation_id}}')",
                        f"({alias}.canonical_request::jsonb ->> 'derivation_id')",
                        1,
                    )
                assert current != original
            assert current == expected
            if engine.dialect.name == "postgresql":
                # Eligibility of the installed guard's exact expression is the
                # contract here; tiny fixtures may naturally prefer seq scans.
                db.execute(text("SET LOCAL enable_seqscan=off"))
                plan = db.scalar(
                    text(
                        "EXPLAIN (FORMAT JSON) SELECT id FROM usage_ledger_operations "
                        "WHERE (canonical_request::jsonb ->> 'derivation_id')=:id"
                    ),
                    {"id": str(UUID(int=0))},
                )
                assert "ix_closed_operation_derivation" in json.dumps(plan)
                for value in ({}, {"derivation_id": None}, {"derivation_id": "id"}, []):
                    assert db.scalar(
                        text(
                            "SELECT (CAST(:body AS jsonb) #>> '{derivation_id}') "
                            "IS NOT DISTINCT FROM (CAST(:body AS jsonb) ->> 'derivation_id')"
                        ),
                        {"body": json.dumps(value)},
                    )
        command.downgrade(Config("alembic.ini"), "0087")
        with engine.connect() as db:
            restored = (
                db.scalar(
                    text("SELECT pg_get_functiondef('aris_closed_auth_insert()'::regprocedure)")
                )
                if engine.dialect.name == "postgresql"
                else db.scalar(
                    text("SELECT sql FROM sqlite_master WHERE name='closed_auth_insert'")
                )
            )
            assert restored == original
    finally:
        engine.dispose()
    command.downgrade(Config("alembic.ini"), "0086")
    command.upgrade(Config("alembic.ini"), "0088")


def test_unlocked_lock_hint_cannot_authorize_a_different_closure(verified_week, monkeypatch):
    from dataclasses import replace

    schedules, definition, clock, service = prepared_closed(verified_week)
    assert service.discover() == 1
    original_hint = service._lock_hint
    captured = []

    def incomplete_hint(id):
        hint = original_hint(id)
        assert hint is not None and hint.operations
        captured.append(hint)
        return replace(hint, operations=hint.operations[:-1])

    with schedules.sessions() as db:
        original_count = db.scalar(select(func.count()).select_from(UsageLedgerEntryRow))
    with monkeypatch.context() as patch:
        patch.setattr(service, "_lock_hint", incomplete_hint)
        result = service.step()
    assert result["state"] == "waiting" and result["reason"] == "RETRYABLE_CONFLICT"
    with schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageLedgerEntryRow)) == original_count
        assert db.scalar(select(func.count()).select_from(ClosedLedgerDeletionRow)) == 0
        assert ClosedLedgerRepository(db).boundary("node-a") is None
    clock["now"] += timedelta(seconds=30)
    assert service.step()["state"] == "ready" and len(captured) == 1


@pytest.mark.parametrize("gate_kind", ["node", "operation"])
def test_postgresql_expected_gate_contention_preserves_failure_budget(
    verified_week, gate_kind, monkeypatch
):
    schedules, _, clock, service = prepared_closed(verified_week)
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("independent PostgreSQL transaction locks")
    assert service.discover() == 1
    with schedules.sessions() as db:
        id = UUID(db.scalar(select(ClosedLedgerWorkRow.work_id)))
        original_count = db.scalar(select(func.count()).select_from(UsageLedgerEntryRow))
    service._index_old_tail(id)
    hint = service._lock_hint(id)
    assert hint is not None and hint.operations
    with monkeypatch.context() as patch:

        def unavailable_hint(id):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Fixture source temporarily unavailable", 503
            )

        patch.setattr(service, "_lock_hint", unavailable_hint)
        assert service.step()["reason"] == "DEPENDENCY_UNAVAILABLE"
    clock["now"] += timedelta(seconds=30)
    with schedules.sessions() as holder:
        UsageLedgerRepository(holder).lock(
            gate_kind, hint.node_id if gate_kind == "node" else str(hint.operations[0])
        )
        for _ in range(4):
            result = service.step()
            assert result["state"] == "waiting" and result["reason"] == "WAITING_LEDGER_GATE"
            assert "diagnostic" not in result
            assert service.next_due_at() == clock["now"] + timedelta(seconds=5)
            with schedules.sessions() as db:
                row = db.get(ClosedLedgerWorkRow, str(id))
                assert row.failures == 1
                assert row.retired_entries == row.retired_operations == 0
                assert row.receipt_fingerprint is None
                assert (
                    db.scalar(select(func.count()).select_from(UsageLedgerEntryRow))
                    == original_count
                )
                assert db.scalar(select(func.count()).select_from(ClosedLedgerDeletionRow)) == 0
                assert ClosedLedgerRepository(db).boundary(hint.node_id) is None
            assert service.step()["state"] == "idle"
            clock["now"] += timedelta(seconds=5)
        holder.rollback()
    assert service.step()["state"] == "ready"
    with schedules.sessions() as db:
        row = db.get(ClosedLedgerWorkRow, str(id))
        assert row.failures == 1 and row.retired_entries > 0


def test_postgresql_batched_operation_locks_preserve_uuid_order(database_url):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    from aris.core.commands.budgets import transaction_budget
    from aris.core.db import build_engine, session_factory

    engine = build_engine(database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("PostgreSQL actual ordered advisory lock evaluation")
    sessions = session_factory(engine)
    ids = tuple(UUID(int=i) for i in (1, 2, 3))
    keys = tuple(
        int.from_bytes(
            hashlib.sha256(b"aris.lyra.ledger.lock\x00operation\x00" + str(id).encode()).digest()[
                :8
            ],
            signed=True,
        )
        for id in ids
    )

    def take_operations():
        with sessions() as db:
            transaction_budget(db, 1000, 2000, 10000)
            UsageLedgerRepository(db).lock_operations(tuple(reversed(ids)))

    def available(key):
        with sessions() as db:
            return db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key})

    try:
        with sessions() as holder, ThreadPoolExecutor(max_workers=1) as pool:
            holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": keys[1]})
            waiting = pool.submit(take_operations)
            try:
                until = monotonic() + 0.8
                while available(keys[0]) and monotonic() < until:
                    sleep(0.005)
                assert not available(keys[0]) and not waiting.done()
                assert available(keys[2])
            finally:
                holder.rollback()
            waiting.result(timeout=3)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "instant,zone,weeks,expected",
    [
        ("2026-11-01T08:30:00+00:00", "America/Vancouver", 1, "2026-10-19T07:00:00+00:00"),
        ("2026-11-02T08:00:00+00:00", "America/Vancouver", 1, "2026-10-26T07:00:00+00:00"),
        ("2026-03-09T07:00:00+00:00", "America/Vancouver", 1, "2026-03-02T08:00:00+00:00"),
        ("2026-12-07T00:00:00+00:00", "UTC", 1, "2026-11-30T00:00:00+00:00"),
    ],
)
def test_natural_week_calendar_sql_equivalence(database_url, instant, zone, weeks, expected):
    from aris.core.db import build_engine

    assert natural_week_start_utc(instant, zone, weeks) == expected
    engine = build_engine(database_url)
    try:
        with engine.connect() as db:
            sql = (
                "SELECT (date_trunc('week',CAST(:instant AS timestamptz) AT TIME ZONE :zone)"
                "-CAST(:weeks AS int)*INTERVAL '1 week') AT TIME ZONE :zone"
                if db.dialect.name == "postgresql"
                else "SELECT aris_week_start(:instant,:zone,:weeks)"
            )
            assert utc(
                datetime.fromisoformat(
                    str(db.scalar(text(sql), dict(instant=instant, zone=zone, weeks=weeks)))
                )
            ) == datetime.fromisoformat(expected)
    finally:
        engine.dispose()


def test_sql_derivation_authority_requires_every_retained_soft_reference(verified_week):
    from aris.modules.lyra.ledger_schemas import ledger_fingerprint
    from aris.modules.lyra.operation_retirement_models import LedgerOperationRetirementRow
    from aris.modules.lyra.operation_retirement_service import LedgerOperationArtifactMaintenance

    schedules, definition, clock, service = prepared_closed(verified_week)
    assert service.discover() == 1
    from aris.modules.lyra.derivation_retirement_service import DerivationArtifactMaintenance

    derivation_exit = DerivationArtifactMaintenance(
        schedules.sessions, service.plans, enabled=True, clock=schedules.clock
    )
    assert derivation_exit.discover() == 1
    for _ in range(8):
        result = derivation_exit.run_once()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Derivation capsule fixture did not complete")
    from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
    from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository

    with schedules.sessions() as db:
        id = UUID(db.scalar(select(ClosedLedgerWorkRow.work_id)))
        derivation_ids = tuple(
            UUID(value)
            for value in db.scalars(
                select(DerivationRetirementRow.derivation_id).order_by(
                    DerivationRetirementRow.derivation_id
                )
            )
        )
        assert derivation_ids
        cap = DerivationRetirementRepository(db).get_many(derivation_ids)[derivation_ids[0]]
        op_id = cap.recording.id
        original = UsageLedgerRepository(db).operation(op_id)
    assert original is not None
    original = original.model_copy(
        update={"receipt": original.receipt.model_copy(update={"duplicate": False})}
    )

    def refuse_unselected_reference(retired):
        with schedules.sessions() as db:
            repo = UsageLedgerRepository(db)
            if not retired:
                request = original.request.model_copy(update={"id": uuid4()})
                receipt = original.receipt.model_copy(
                    update={
                        "id": request.id,
                        "effect": "already_recorded",
                        "request_fingerprint": ledger_fingerprint(
                            "request", canonical_ledger(request)
                        ),
                    }
                )
                repo.record_operation(request, receipt)
                db.flush()
            row = db.get(ClosedLedgerWorkRow, str(id))
            proof = service.verifier.verify_in_transaction(db, id)
            source = service._source_proof(db, proof)
            head = repo.head("node-a")
            row.state, row.transient_guard = "running", 1
            row.through_revision = head.revision
            row.source_proof_fingerprint, row.canonical_source_proof = (
                source.fingerprint,
                canonical_ledger(source),
            )
            db.flush()
            for entry, fp in zip(
                original.receipt.entries, original.receipt.entry_fingerprints, strict=True
            ):
                db.add(
                    ClosedLedgerDeletionRow(
                        work_id=str(id),
                        table_name="usage_ledger_entries",
                        row_id=str(entry),
                        fingerprint=fp,
                    )
                )
            db.flush()
            db.add(
                ClosedLedgerDeletionRow(
                    work_id=str(id),
                    table_name="usage_ledger_operations",
                    row_id=str(op_id),
                    fingerprint=ledger_fingerprint("result", canonical_ledger(original.receipt)),
                )
            )
            db.flush()
            # Keep the second ordinary operation (or original retired-operation
            # capsule) un-authorized. Its logical derivation reference must pin it.
            db.add(
                ClosedLedgerDeletionRow(
                    work_id=str(id),
                    table_name="usage_derivations",
                    row_id=str(original.request.derivation_id),
                    fingerprint="0" * 64,
                )
            )
            with pytest.raises(DBAPIError):
                db.flush()
            db.rollback()

    refuse_unselected_reference(False)
    operations = LedgerOperationArtifactMaintenance(
        schedules.sessions, service.plans, enabled=True, clock=schedules.clock
    )
    assert operations.discover() == 1
    for _ in range(8):
        result = operations.run_once()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Operation capsule fixture did not complete")
    with schedules.sessions() as db:
        assert db.get(LedgerOperationRetirementRow, str(op_id)) is not None
    refuse_unselected_reference(True)
    assert service.step()["state"] == "ready"
    assert service.step()["state"] == "completed"


def test_mixed_retained_segment_cannot_be_marked_and_still_installs_time_fence(
    verified_week, monkeypatch
):
    from aris.modules.lyra.closed_ledger_delete_repo import select_closed_prefix

    schedules, definition, clock, service = prepared_closed(verified_week)
    assert service.discover() == 1
    new_head = append_future_sampling(
        schedules, definition, clock, verified_week[4], verified_week[6], monkeypatch
    )
    from aris.modules.lyra.ledger_segment_schemas import CaptureLedgerSegment
    from aris.modules.lyra.ledger_segment_service import LedgerSegmentService
    from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext

    config = ledger_read_configuration("node-a")
    LedgerSegmentService(schedules.sessions, configuration=config, clock=schedules.clock).capture(
        UsageTraceConsumeContext(request_id="mixed-boundary-fixture"),
        CaptureLedgerSegment(
            id=uuid4(), target=new_head, expected_configuration_fingerprint=config.fingerprint
        ),
    )
    with schedules.sessions() as db:
        work = db.scalar(select(ClosedLedgerWorkRow))
        stamp = utc(work.sealed_before)
        indexed = LedgerSegmentRepository(db).latest("node-a")
        assert indexed is not None and indexed.request.target == new_head
        assert any(e.end_at > stamp for e in indexed.entries)
        # A newly configured later-first-week plan cannot claim an earlier prefix.
        with pytest.raises(DomainError) as missing:
            select_closed_prefix(db, "node-a", 0, stamp, stamp, stamp)
        assert missing.value.code == "CLOSED_SUMMARY_MISSING"
    # Direct SQL cannot mark the actual protected mixed segment, even if a caller
    # raises through_revision or lies about its claimed end time.
    from aris.modules.lyra.closed_ledger_models import ClosedLedgerBoundaryRow

    for claimed_end in (indexed.entries[-1].end_at, stamp):
        with schedules.sessions() as db:
            row = db.scalar(select(ClosedLedgerWorkRow))
            proof = service.verifier.verify_in_transaction(db, UUID(row.work_id))
            source = service._source_proof(db, proof)
            row.through_revision = new_head.revision
            row.state, row.transient_guard = "running", 1
            row.canonical_source_proof, row.source_proof_fingerprint = (
                canonical_ledger(source),
                source.fingerprint,
            )
            db.flush()
            bad = {
                "fingerprint": "a" * 64,
                "source_proof_fingerprint": source.fingerprint,
                "daily_proof_fingerprint": proof.fingerprint,
                "segment": indexed.reference().model_dump(mode="json"),
                "minimum_start": indexed.entries[0].start_at.isoformat(),
                "maximum_end": claimed_end.isoformat(),
                "first_revision": indexed.entries[0].revision,
            }
            marker = {
                "assessment_scope": "closed_ledger_segment",
                "boundary_fingerprint": "a" * 64,
                "segment_id": str(indexed.request.id),
            }
            db.add(
                ClosedLedgerBoundaryRow(
                    node_id="node-a",
                    work_id=row.work_id,
                    segment_id=str(indexed.request.id),
                    revision=new_head.revision,
                    sealed_before=stamp,
                    fingerprint="a" * 64,
                    canonical_boundary=json.dumps(bad),
                    canonical_marker=json.dumps(marker),
                )
            )
            with pytest.raises(DBAPIError):
                db.flush()
            db.rollback()
    outcome = service.step()
    assert outcome["state"] == "completed" and outcome["deferred_boundary_entries"] <= 128, outcome
    with schedules.sessions() as db:
        # No complete old segment can exit yet, but the closed time cannot be
        # written or queried again even without a physical segment boundary.
        assert ClosedLedgerRepository(db).boundary("node-a") is None
        with pytest.raises(DomainError) as expired:
            ClosedLedgerRepository(db).require_retained("node-a", stamp - timedelta(seconds=1))
        assert expired.value.status == 410
        ClosedLedgerRepository(db).require_retained("node-a", stamp)
        with pytest.raises(DomainError) as old_report:
            ClosedLedgerRepository(db).retained_report_boundary(
                "node-a", stamp - timedelta(seconds=1)
            )
        assert old_report.value.status == 410
        assert ClosedLedgerRepository(db).retained_report_boundary("node-a", stamp) is None


def test_postgresql_old_writer_waiting_on_closure_is_rejected_inside_same_node_gate(
    verified_week, ledger, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, local

    schedules, definition, clock, service = prepared_closed(verified_week)
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL advisory writer/closure gate")
    assert service.discover() == 1
    at_boundary, release, writer_waiting = Event(), Event(), Event()
    original_boundary = ClosedLedgerRepository.advance_boundary
    original_lock = UsageLedgerRepository.lock
    state = local()

    def pause_boundary(self, *a, **kw):
        at_boundary.set()
        assert release.wait(10)
        return original_boundary(self, *a, **kw)

    def watch_lock(self, namespace, key, **kw):
        if namespace == "node" and getattr(state, "writer", False):
            writer_waiting.set()
        return original_lock(self, namespace, key, **kw)

    def old_post():
        state.writer = True
        return ledger[0].post(UsagePostingContext(request_id="race-old-post"), ledger[1])

    with monkeypatch.context() as patch:
        patch.setattr(ClosedLedgerRepository, "advance_boundary", pause_boundary)
        patch.setattr(UsageLedgerRepository, "lock", watch_lock)
        with ThreadPoolExecutor(max_workers=2) as pool:
            closing = pool.submit(service.step)
            assert at_boundary.wait(10)
            posting = pool.submit(old_post)
            try:
                assert writer_waiting.wait(10) and not posting.done()
            finally:
                release.set()
            assert closing.result(timeout=15)["state"] == "ready"
            with pytest.raises(DomainError) as expired:
                posting.result(timeout=15)
            assert expired.value.status == 410
    assert service.step()["state"] == "completed"
    with schedules.sessions() as db:
        assert db.get(UsageLedgerOperationRow, str(ledger[1].id)) is None
