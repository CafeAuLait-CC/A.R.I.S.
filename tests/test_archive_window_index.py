import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, insert, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from aris.modules.vega.models import AgentMessage, ArchivedComputeTime, Node
from aris.modules.vega.usage_archive_schemas import UsageArchiveFreeze, UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from tests.test_heartbeat import beat, heartbeat


def test_window_metadata_boundaries_and_nonempty_index_migration(client):
    assert beat(client, heartbeat()).status_code == 200
    engine = client.app.state.engine
    start = datetime.now(UTC) - timedelta(minutes=5)
    end = start + timedelta(minutes=1)
    with Session(engine) as db, db.begin():
        original = db.scalars(select(AgentMessage)).one()
        original.observed_at, original.received_at = start, end - timedelta(microseconds=1)
        for seq, observed in (
            (2, end - timedelta(microseconds=1)),
            (3, end),
            (4, start - timedelta(microseconds=1)),
        ):
            db.add(
                AgentMessage(
                    id=str(uuid4()),
                    message_id=str(uuid4()),
                    agent_id=original.agent_id,
                    node_id=original.node_id,
                    seq=seq,
                    message_kind="heartbeat",
                    fingerprint="a" * 64,
                    observed_at=observed,
                    received_at=end,
                    applied_to_current=False,
                    payload={"fixture": "metadata-window"},
                )
            )
        db.add(
            Node(
                id="other-node",
                agent_id="other-agent",
                hostname="other.invalid",
                agent_version="fixture",
                observed_at=start,
                received_at=start,
            )
        )
        db.flush()
        db.add(
            AgentMessage(
                id=str(uuid4()),
                message_id=str(uuid4()),
                agent_id="other-agent",
                node_id="other-node",
                seq=1,
                message_kind="heartbeat",
                fingerprint="b" * 64,
                observed_at=start,
                received_at=end,
                applied_to_current=False,
                payload={},
            )
        )

    def snapshot():
        with engine.connect() as db:
            rows = (
                db.execute(select(*AgentMessage.__table__.c).order_by(AgentMessage.id))
                .mappings()
                .all()
            )
        return hashlib.sha256(
            json.dumps([dict(v) for v in rows], sort_keys=True, default=str).encode()
        ).hexdigest()

    def read():
        with Session(engine) as db:
            return VegaUsageArchive(sessionmaker(engine)).observed_window_storage_in_transaction(
                db, UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a"), start, end
            )

    before = snapshot()
    expected = read()
    assert (expected.messages, expected.late_arrivals, expected.first_seq, expected.last_seq) == (
        2,
        1,
        1,
        2,
    )
    command.downgrade(Config("alembic.ini"), "0092")
    assert "ix_agent_messages_source_observed" not in {
        v["name"] for v in inspect(engine).get_indexes("agent_messages")
    }
    assert snapshot() == before and read() == expected
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    assert snapshot() == before and read() == expected
    command.downgrade(Config("alembic.ini"), "0093")
    if engine.dialect.name == "postgresql":
        index = next(
            v
            for v in inspect(engine).get_indexes("agent_messages")
            if v["name"] == "ix_agent_messages_source_observed"
        )
        assert index["dialect_options"]["postgresql_include"] == ["seq", "received_at"]
    assert snapshot() == before and read() == expected
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    assert snapshot() == before and read() == expected


def test_postgresql_generic_archive_window_uses_index_only_metadata(
    settings, client, record_property
):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("native PostgreSQL planner contract")
    assert beat(client, heartbeat()).status_code == 200
    start = datetime(2026, 11, 16, tzinfo=UTC)
    rows = [
        dict(
            id=str(uuid4()),
            message_id=str(uuid4()),
            agent_id="agent-a",
            node_id="node-a",
            seq=i + 2,
            message_kind="telemetry" if i % 2 == 0 else "heartbeat",
            fingerprint="a" * 64,
            observed_at=start + timedelta(minutes=i),
            received_at=start + timedelta(minutes=i, seconds=30),
            applied_to_current=False,
            payload={"fixture": "wide-archive", "padding": "x" * 1200},
        )
        for i in range(24000)
    ]
    with engine.begin() as db:
        db.execute(insert(AgentMessage), rows)
        db.execute(
            insert(ArchivedComputeTime),
            [
                {
                    "message_row_id": row["id"],
                    "observed_at": start + timedelta(days=2, hours=1)
                    if i == 22000
                    else row["observed_at"],
                }
                for i, row in enumerate(rows)
                if i % 2 == 0 and i != 23998
            ],
        )
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
        db.execute(text("VACUUM (ANALYZE) agent_messages"))
        db.execute(text("VACUUM (ANALYZE) agent_message_compute_times"))
    with engine.begin() as db:
        db.execute(text("SET LOCAL plan_cache_mode=force_generic_plan"))
        db.execute(
            text(
                "PREPARE archive_window(text,text,timestamptz,timestamptz) AS "
                "SELECT count(*),count(*) FILTER (WHERE received_at >= $4),min(seq),max(seq) "
                "FROM agent_messages WHERE agent_id=$1 AND node_id=$2 "
                "AND observed_at >= $3 AND observed_at < $4"
            )
        )
        left, right = start + timedelta(minutes=12000), start + timedelta(minutes=13000)
        from psycopg import sql

        statement = sql.SQL("EXECUTE archive_window({})").format(
            sql.SQL(",").join(sql.Literal(v) for v in ("agent-a", "node-a", left, right))
        )
        with db.connection.driver_connection.cursor() as cursor:
            cursor.execute(sql.SQL("EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) ") + statement)
            plan = cursor.fetchone()[0]
            cursor.execute(statement)
            actual = cursor.fetchone()
        db.execute(text("DEALLOCATE archive_window"))
    nodes = []

    def visit(v):
        nodes.append(v)
        for child in v.get("Plans", []):
            visit(child)

    visit(plan[0]["Plan"])
    archive_scans = [v for v in nodes if v.get("Relation Name") == "agent_messages"]
    assert archive_scans and all(
        v["Node Type"] == "Index Only Scan" and v.get("Heap Fetches") == 0 for v in archive_scans
    )
    assert actual == (1000, 0, 12002, 13001)
    record_property("generic_window_execution_ms", plan[0]["Execution Time"])
    record_property(
        "generic_window_heap_fetches", sum(v.get("Heap Fetches", 0) for v in archive_scans)
    )

    captured = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "LEFT OUTER JOIN agent_message_compute_times" in statement:
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        source = VegaUsageArchive(sessionmaker(engine))
        freezes = tuple(
            UsageArchiveFreeze(
                source=UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a"),
                start_at=start + timedelta(days=i),
                end_at=start + timedelta(days=i + 1),
                read_at=start + timedelta(days=7),
                through_seq=0,
            )
            for i in range(7)
        )
        with Session(engine) as db:
            actual_arrivals = source.arrivals_outside_freezes_in_transaction(db, freezes)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert actual_arrivals == (1441, 1441, 1442, 1441, 1441, 1441, 1441)
    assert len(captured) == 1
    statement, parameters = captured[0]
    with engine.connect() as db:
        with db.connection.driver_connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " + statement, parameters)
            arrivals_plan = cursor.fetchone()[0]
    nodes.clear()
    visit(arrivals_plan[0]["Plan"])
    arrivals_scans = [v for v in nodes if v.get("Relation Name") == "agent_messages"]
    assert arrivals_scans and all(
        v["Node Type"] == "Index Only Scan" and v.get("Heap Fetches") == 0 for v in arrivals_scans
    )
    record_property("late_arrivals_execution_ms", arrivals_plan[0]["Execution Time"])
    record_property(
        "late_arrivals_heap_fetches", sum(v.get("Heap Fetches", 0) for v in arrivals_scans)
    )

    # Exercise the exact SQLAlchemy query against the same large archive and
    # inspect the body probe separately from the lightweight length checks.
    import re

    from aris.modules.vega.repo import VegaRepository
    from aris.modules.vega.usage_archive_schemas import UsageArchiveQuery

    query = UsageArchiveQuery(
        agent_id="agent-a", node_id="node-a", after_seq=12000, through_seq=12032
    )
    captured.clear()

    def capture_prefix(_conn, _cursor, statement, parameters, _ctx, _many):
        captured.append((statement, parameters))

    with Session(engine) as db:
        db.execute(text("SET LOCAL plan_cache_mode=force_generic_plan"))
        event.listen(engine, "before_cursor_execute", capture_prefix)
        try:
            for budget in (1, 2097152):
                _, size, selected = VegaRepository(db).usage_prefix(query, max_characters=budget)
                assert size > 1 and len(selected) == (0 if budget == 1 else 32)
        finally:
            event.remove(engine, "before_cursor_execute", capture_prefix)
        assert len(captured) == 2
        with db.connection().connection.driver_connection.cursor() as cursor:
            for (statement, params), loops in zip(captured, (0, 32), strict=True):
                names = list(params)
                prepared = re.sub(
                    r"%\((\w+)\)s",
                    lambda m, names=names: "$" + str(names.index(m[1]) + 1),
                    statement,
                )
                cursor.execute("PREPARE prefix_test AS " + prepared)
                cmd = sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE prefix_test({})").format(
                    sql.SQL(",").join(sql.Literal(params[name]) for name in names)
                )
                cursor.execute(cmd)
                nodes.clear()
                visit(cursor.fetchone()[0][0]["Plan"])
                cursor.execute("DEALLOCATE prefix_test")
                scans = [n for n in nodes if n.get("Relation Name") == "agent_messages"]
                assert len(scans) == 2 and all(n["Node Type"] == "Index Scan" for n in scans)
                body = [n for n in scans if n.get("Parent Relationship") == "SubPlan"]
                assert len(body) == 1 and body[0]["Actual Loops"] == loops
                assert all(n["Actual Rows"] <= 32 for n in scans)
