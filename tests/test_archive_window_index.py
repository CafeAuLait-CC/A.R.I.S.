import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import insert, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from aris.modules.vega.models import AgentMessage, Node
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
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
            message_kind="heartbeat",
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
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
        db.execute(text("VACUUM (ANALYZE) agent_messages"))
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
