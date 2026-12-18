from datetime import timedelta

import pytest
from sqlalchemy import event, text, update

from aris.core.access.history_repo import MappingHistoryRepository
from aris.core.access.history_schemas import HistoricalNodeUserBatch, mapping_history_fingerprint
from aris.core.access.models import NodeUserMapping
from aris.core.contracts import DomainError
from tests.test_administration import NOW, admin_state
from tests.test_mapping_history import assign, history_state, query, remove

__all__ = ["admin_state", "history_state"]


def test_same_time_last_revision_removal_and_frozen_batch_match_single_reads(history_state):
    _, sessions, _, _, users, clock, history = history_state
    first = assign(history_state, 10)
    second = assign(history_state, 10, 1, expected=users[0])
    clock["now"] = NOW + timedelta(seconds=200)
    with sessions() as db:
        assert (
            MappingHistoryRepository(db)
            .projection_heads((("node-a", "linux-user"),))["node-a", "linux-user"]
            .latest_by_time
        )
    remove(history_state, 20, 1)
    clock["now"] = NOW + timedelta(seconds=200)
    for revision in (first.revision, second.revision, None):
        queries = tuple(
            query(start, end, revision=revision)
            for start, end in ((10, 20), (10, 21), (20, 25), (20, 25))
        )
        result = history.resolve_many(HistoricalNodeUserBatch(queries=queries))
        assert result.answers == tuple(
            history.resolve(item.model_copy(update={"through_revision": result.directory_revision}))
            for item in queries
        )
        assert result.answers[-1].user_id == (
            result.answers[0].user_id if revision is not None else None
        )


def test_latest_revision_alone_cannot_prove_the_last_effective_mapping(history_state, monkeypatch):
    _, sessions, _, _, users, clock, history = history_state
    assign(history_state, 30)
    original = MappingHistoryRepository.append

    def backdated_fixture(repo, entry):
        earlier = entry.model_copy(update={"effective_at": NOW + timedelta(seconds=10)})
        original(
            repo, earlier.model_copy(update={"fingerprint": mapping_history_fingerprint(earlier)})
        )

    # Insert a self-consistent row out of time order behind the normal write guard.
    with monkeypatch.context() as patch:
        patch.setattr(MappingHistoryRepository, "append", backdated_fixture)
        assign(history_state, 40, 1, expected=users[0])
    clock["now"] = NOW + timedelta(seconds=200)
    with sessions() as db:
        key = ("node-a", "linux-user")
        projection = MappingHistoryRepository(db).projection_heads((key,))[key]
        assert not projection.latest_by_time
    result = history.resolve_many(HistoricalNodeUserBatch(queries=(query(40, 50),)))
    assert str(result.answers[0].user_id) == users[0]
    assert result.answers[0] == history.resolve(query(40, 50, revision=result.directory_revision))


def test_batch_and_single_answers_match_across_boundaries_and_frozen_revisions(history_state):
    _, sessions, _, _, users, clock, history = history_state
    first = assign(history_state, 10)
    assign(history_state, 20, 1, expected=users[0])
    remove(history_state, 30, 1)
    assign(history_state, 40)
    assign(history_state, 50, 1, username="second-user", node="node-b")
    clock["now"] = NOW + timedelta(seconds=200)
    for bound in (None, first.revision):
        queries = tuple(
            query(start, end, revision=bound)
            for start, end in ((0, 5), (10, 20), (15, 25), (20, 30), (25, 35), (30, 40), (40, 60))
        ) + (
            query(55, 60, revision=bound).model_copy(
                update={"node_id": "node-b", "os_username": "second-user"}
            ),
            query(55, 60, revision=bound).model_copy(update={"os_username": "missing"}),
        )
        with sessions() as db:
            result = history.resolve_many_in_transaction(
                db, HistoricalNodeUserBatch(queries=queries)
            )
            expected = tuple(
                history.resolve_in_transaction(
                    db, value.model_copy(update={"through_revision": result.directory_revision})
                )
                for value in queries
            )
            assert result.answers == expected
            assert {value.reason for value in result.answers} >= {
                "HISTORY_DOES_NOT_COVER_INTERVAL",
                "VERIFIED_USER_COVERS_INTERVAL",
            }


def test_many_unique_intervals_share_proven_final_mapping_and_directory_bookends(history_state):
    _, sessions, engine, _, _, clock, history = history_state
    assign(history_state, 0)
    clock["now"] = NOW + timedelta(seconds=300)
    request = HistoricalNodeUserBatch(
        queries=tuple(query(index, index + 1) for index in range(1, 129))
    )
    statements = []

    def count(_db, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    with sessions() as db:
        event.listen(engine, "before_cursor_execute", count)
        try:
            result = history.resolve_many_in_transaction(db, request)
        finally:
            event.remove(engine, "before_cursor_execute", count)
    assert len(result.answers) == 128 and all(row.status == "resolved" for row in result.answers)
    assert len(statements) == 4
    assert sum("FROM access_directory_state" in statement for statement in statements) == 2
    assert not any(statement.startswith(("UPDATE", "INSERT", "DELETE")) for statement in statements)


def test_maximum_distinct_projection_keys_are_bounded_and_preserve_unmapped_rows(history_state):
    _, sessions, engine, _, _, clock, _ = history_state
    assign(history_state, 10)
    clock["now"] = NOW + timedelta(seconds=200)
    keys = (("node-a", "linux-user"),) + tuple(
        ("node-a", "absent-" + str(index)) for index in range(127)
    )
    statements = []

    def count(_db, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    with sessions() as db:
        event.listen(engine, "before_cursor_execute", count)
        try:
            result = MappingHistoryRepository(db).projection_heads(keys)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert result[keys[0]].latest is not None
        assert result[keys[0]].latest.after == result[keys[0]].current
        assert result[keys[0]].latest_by_time
        assert all(result[key].latest is result[key].current is None for key in keys[1:])
        with pytest.raises(ValueError):
            MappingHistoryRepository(db).projection_heads(keys + (("node-b", "another"),))
        with pytest.raises(ValueError):
            MappingHistoryRepository(db).projection_heads((keys[0], keys[0]))
    assert len(statements) == 2


def test_batch_projection_mismatch_is_not_hidden_by_old_revisions(history_state):
    _, sessions, _, _, users, clock, history = history_state
    first = assign(history_state, 10)
    clock["now"] = NOW + timedelta(seconds=200)
    with sessions.begin() as db:
        db.execute(
            update(NodeUserMapping)
            .where(NodeUserMapping.node_id == "node-a", NodeUserMapping.os_username == "linux-user")
            .values(user_id=users[1])
        )
    with pytest.raises(DomainError) as error:
        history.resolve_many(
            HistoricalNodeUserBatch(queries=(query(10, 20, revision=first.revision),))
        )
    assert error.value.code == "DEPENDENCY_UNAVAILABLE"


def test_repeatable_snapshot_batch_does_not_leak_into_a_later_transaction(
    history_state, monkeypatch
):
    _, sessions, engine, _, users, clock, history = history_state
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL repeatable snapshot and concurrent directory revisions")
    assign(history_state, 0)
    clock["now"] = NOW + timedelta(seconds=200)
    original = MappingHistoryRepository.projection_heads
    fired = False

    def changed(repo, keys):
        nonlocal fired
        result = original(repo, keys)
        if not fired:
            fired = True
            assign(history_state, 100, 1, expected=users[0])
            clock["now"] = NOW + timedelta(seconds=200)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(MappingHistoryRepository, "projection_heads", changed)
        with sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            old = history.resolve_many_in_transaction(
                db, HistoricalNodeUserBatch(queries=(query(110, 120),))
            )
            assert str(old.answers[0].user_id) == users[0]
            db.rollback()
            current = history.resolve_many_in_transaction(
                db, HistoricalNodeUserBatch(queries=(query(110, 120),))
            )
            assert str(current.answers[0].user_id) == users[1]
            assert current.directory_revision > old.directory_revision
            assert not any(key.startswith("aris.identity") for key in db.info)
