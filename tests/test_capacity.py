import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from aris.apps.ops import storage
from aris.core.capacity import (
    CapacityReport,
    CapacitySnapshot,
    RelationSize,
    compare_capacity,
    measure_capacity,
)
from aris.core.db import Base

NOW = datetime(2026, 12, 18, tzinfo=UTC)


def sample(seconds, *items):
    return CapacitySnapshot(
        measured_at=NOW + timedelta(seconds=seconds),
        scope_sha256="c" * 64,
        database_bytes=10000 + seconds,
        schema_bytes=sum(total for _, _, total, _ in items),
        relations=tuple(
            RelationSize(oid=oid, name=name, total_bytes=total, index_bytes=index)
            for oid, name, total, index in items
        ),
    )


def test_relative_sizes_use_identity_not_names_and_count_indexes_once():
    before = sample(
        0, (1, "alpha", 200, 70), (2, "beta", 400, 80), (3, "old", 120, 20), (4, "same", 120, 90)
    )
    after = sample(
        600, (1, "alpha", 350, 160), (8, "beta", 30, 20), (3, "new", 90, 10), (4, "same", 120, 90)
    )
    diff = compare_capacity(before, after)
    assert diff.elapsed_seconds == 600 and diff.database_bytes_delta == 600
    assert [
        (r.name, r.change, r.total_bytes_delta, r.index_bytes_delta) for r in diff.relation_changes
    ] == [
        ("beta", "removed", -400, -80),
        ("alpha", "resized", 150, 90),
        ("beta", "added", 30, 20),
        ("new", "renamed", -30, -10),
    ]
    assert diff.relation_changes[-1].previous_name == "old"
    assert (
        sum(row.total_bytes_delta for row in diff.relation_changes)
        == diff.schema_bytes_delta
        == -250
    )
    report = CapacityReport(snapshot=after, comparison=diff)
    assert CapacityReport.model_validate_json(report.model_dump_json()) == report


def test_missing_scope_unrelated_snapshots_and_malformed_inventory_are_rejected():
    a, b = sample(0), sample(1)
    for wrong in (None, "d" * 64):
        with pytest.raises(ValueError, match="same verified"):
            compare_capacity(a, b.model_copy(update={"scope_sha256": wrong}))
    with pytest.raises(ValueError, match="same verified"):
        compare_capacity(
            a.model_copy(update={"scope_sha256": None}), b.model_copy(update={"scope_sha256": None})
        )
    with pytest.raises(ValueError, match="earlier"):
        compare_capacity(b, a)
    for bad in (
        [(1, "a", 1, 2)],
        [(1, "a", 1, 1), (1, "b", 2, 0)],
        [(1, "a", 1, 0), (2, "a", 3, 1)],
    ):
        with pytest.raises(ValueError, match="Inconsistent"):
            sample(1, *bad)
    with pytest.raises(ValueError):
        CapacitySnapshot.model_validate({**b.model_dump(), "schema_bytes": 22})


def test_capacity_options_prevent_unintended_other_reads(tmp_path, monkeypatch):
    path = tmp_path / "oversize"
    path.write_bytes(b" " * (1024 * 1024 + 1))
    monkeypatch.setattr(storage, "Settings", lambda: pytest.fail("Must fail before connecting"))
    for flags in (
        ["--capacity-only", "--pending-types"],
        ["--compare-to", str(path)],
        ["--capacity-only", "--compare-to", str(path)],
        ["--capacity-only", "--ledger-entry-after", "0"],
    ):
        monkeypatch.setattr(sys, "argv", ["aris-storage", *flags])
        with pytest.raises(SystemExit) as stop:
            storage.run()
        assert stop.value.code == 2


def test_capacity_command_uses_metadata_only(client, monkeypatch, tmp_path, capsys):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        with pytest.raises(ValueError, match="PostgreSQL"):
            measure_capacity(engine)
        return
    queries = []

    def record(conn, cursor, sql, params, context, many):
        queries.append(" ".join(sql.lower().split()))

    monkeypatch.setattr(storage, "Settings", lambda: SimpleNamespace(database_url="test"))
    monkeypatch.setattr(storage, "build_engine", lambda _: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(sys, "argv", ["aris-storage", "--capacity-only"])
    event.listen(engine, "before_cursor_execute", record)
    try:
        storage.run()
        raw = capsys.readouterr().out
        first = CapacityReport.model_validate_json(raw)
        assert first.snapshot.database_bytes >= first.snapshot.schema_bytes > 0
        assert first.comparison is None
        assert {row.name for row in first.snapshot.relations} == set(Base.metadata.tables) | {
            "alembic_version"
        }
        assert len(queries) <= 8
        assert all(q.startswith(("set ", "select ")) for q in queries)
        assert any("read only" in q for q in queries)
        assert not any(
            "count(" in q
            or "payload" in q
            or "from event_outbox" in q
            or "from agent_messages" in q
            for q in queries
        )
        assert first.snapshot.scope_sha256 is not None
        path = tmp_path / "snapshot.json"
        path.write_text(raw)
        monkeypatch.setattr(
            sys, "argv", ["aris-storage", "--capacity-only", "--compare-to", str(path)]
        )
        storage.run()
        second = CapacityReport.model_validate_json(capsys.readouterr().out)
        assert second.comparison.since == first.snapshot.measured_at
        assert (
            second.comparison.schema_bytes_delta
            == second.snapshot.schema_bytes - first.snapshot.schema_bytes
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
