from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from aris.core.contracts import DomainError
from aris.modules.lyra import ledger_segment_decode
from aris.modules.lyra.closed_ledger_models import ClosedLedgerBoundaryRow, ClosedLedgerWorkRow
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_segment_decode import segment_decoding_scope
from aris.modules.lyra.models import LedgerSegmentRow
from tests.test_closed_ledger_prefix import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared_closed,
    source_weekly_recording,
    verified_week,
)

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


@pytest.fixture
def closed_boundary(verified_week):
    schedules, _, _, maintenance = prepared_closed(verified_week)
    assert maintenance.discover() == 1
    for _ in range(12):
        outcome = maintenance.step()
        if outcome["state"] == "completed":
            break
        assert outcome["state"] == "ready", outcome
    else:
        pytest.fail("Real closed prefix did not complete")
    with schedules.sessions() as db:
        boundary = ClosedLedgerRepository(db).boundary("node-a")
    assert boundary is not None
    return schedules, boundary


def readonly(db):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))


def test_closed_fact_reuse_keeps_ranges_heads_mutation_and_transaction_boundaries(
    closed_boundary, monkeypatch
):
    schedules, original = closed_boundary
    engine = schedules.sessions.kw["bind"]
    statements = []

    def executed(conn, cursor, statement, *args):
        if any(
            "FROM " + name + " " in statement or "FROM " + name + "\n" in statement
            for name in (
                "usage_closed_ledger_boundaries",
                "usage_closed_ledger_work",
                "usage_ledger_segments",
            )
        ):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", executed)
    try:
        with schedules.sessions() as db:
            if engine.dialect.name != "postgresql":
                db.connection()
                with segment_decoding_scope(db):
                    repo = ClosedLedgerRepository(db)
                    assert repo.boundary("node-a") == original
                    assert repo.boundary("node-a") == original and len(statements) == 2
                with pytest.raises(ValueError):
                    with segment_decoding_scope(db, reuse_queries=True):
                        pytest.fail("SQLite must not reuse SQL results")
                return
            readonly(db)
            before = dict(db.info)
            with segment_decoding_scope(db, reuse_queries=True):
                repo = ClosedLedgerRepository(db)
                first = repo.boundary("node-a")
                assert first == original and len(statements) == 1
                scope = db.info[ledger_segment_decode._SCOPE]
                # Even a caller forcibly mutating its frozen DTO cannot alter the private fact.
                object.__setattr__(first, "sealed_before", first.sealed_before + timedelta(days=1))
                assert repo.boundary("node-a") == original  # Private canonical fact is unchanged.
                repo.require_retained("node-a", original.sealed_before)
                with pytest.raises(DomainError) as expired:
                    repo.require_retained(
                        "node-a", original.sealed_before - timedelta(microseconds=1)
                    )
                assert expired.value.code == "USAGE_DETAIL_EXPIRED"
                assert UsageLedgerRepository(db).require_head(original.segment.head)
                with pytest.raises(DomainError) as different:
                    UsageLedgerRepository(db).require_head(
                        original.segment.head.model_copy(update={"fingerprint": "0" * 64})
                    )
                assert different.value.code == "USAGE_DETAIL_EXPIRED" and len(statements) == 1
                assert repo.boundary("missing-node") is None
                assert repo.boundary("missing-node") is None
                assert len(statements) == 3  # Absence is deliberately not retained.
                db.commit()
                assert scope.closed and scope.encoded_bytes == 0 and not scope.boundaries
                assert ledger_segment_decode._SCOPE not in db.info
                readonly(db)
                start = len(statements)
                assert repo.boundary("node-a") == original
                assert len(statements) == start + 1
            assert db.info == before
            with segment_decoding_scope(db, reuse_queries=True):
                outer = db.info[ledger_segment_decode._SCOPE]
                assert repo.boundary("node-a") == original
                with pytest.raises(RuntimeError, match="nested interruption"):
                    with segment_decoding_scope(db, reuse_queries=True):
                        assert repo.boundary("node-a") == original
                        raise RuntimeError("nested interruption")
                assert outer.closed and not outer.boundaries
                start = len(statements)
                assert repo.boundary("node-a") == original
                assert len(statements) == start + 1
            db.rollback()
        for limit_name in ("MAX_SNAPSHOT_QUERIES", "MAX_LEDGER_WINDOW_SEGMENT_BYTES"):
            with monkeypatch.context() as patch, schedules.sessions() as db:
                patch.setattr(ledger_segment_decode, limit_name, 0)
                readonly(db)
                with segment_decoding_scope(db, reuse_queries=True):
                    repo = ClosedLedgerRepository(db)
                    assert repo.boundary("node-a") == original
                    start = len(statements)
                    assert repo.boundary("node-a") == original
                    assert len(statements) == start + 1
        with schedules.sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ WRITE"))
            with pytest.raises(ValueError, match="read-only repeatable"):
                with segment_decoding_scope(db, reuse_queries=True):
                    pytest.fail("Read-write transaction reused a boundary")
            with segment_decoding_scope(db):
                repo = ClosedLedgerRepository(db)
                assert repo.boundary("node-a") == original
                start = len(statements)
                assert repo.boundary("node-a") == original
                assert len(statements) == start + 1
    finally:
        event.remove(engine, "before_cursor_execute", executed)


def test_first_closed_fact_still_rejects_bad_receipt_marker_and_fingerprint(
    closed_boundary, monkeypatch
):
    schedules, original = closed_boundary
    postgres = schedules.sessions.kw["bind"].dialect.name == "postgresql"
    for model, changes in (
        (ClosedLedgerBoundaryRow, {"fingerprint": "0" * 64}),
        (ClosedLedgerWorkRow, {"canonical_proof": "{}"}),
        (ClosedLedgerWorkRow, {"source_proof_fingerprint": "0" * 64}),
        (LedgerSegmentRow, {"canonical_segment": "{}"}),
        (ClosedLedgerBoundaryRow, {"canonical_marker": "{}"}),
    ):
        with schedules.sessions() as db:
            if postgres:
                readonly(db)
            else:
                db.connection()
            # The header and both proofs now arrive in one LEFT JOIN. Corrupt
            # the joined input before validation without mutating ORM state.
            repo = ClosedLedgerRepository(db)
            verify = repo._verified_boundary

            def corrupted(*joined, model=model, changes=changes, original_verify=verify):
                inputs = list(joined)
                index = next(i for i, value in enumerate(inputs) if isinstance(value, model))
                row = inputs[index]
                inputs[index] = SimpleNamespace(
                    **{**{c.name: getattr(row, c.name) for c in model.__table__.c}, **changes}
                )
                return original_verify(*inputs)

            with monkeypatch.context() as patch:
                patch.setattr(repo, "_verified_boundary", corrupted)
                with segment_decoding_scope(db, reuse_queries=postgres):
                    with pytest.raises(DomainError, match="boundary is inconsistent"):
                        repo.boundary("node-a")
            assert ClosedLedgerRepository(db).boundary("node-a") == original
