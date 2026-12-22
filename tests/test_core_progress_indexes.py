"""Additive lookup indexes preserve rows and cover custom/generic exact Core selectors."""

import hashlib
import json
import re
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, insert, inspect, text

from aris.core.audit import AuditEntry
from aris.core.db import build_engine, session_factory
from aris.core.derived_log_repo import ClosedLogRepository
from aris.core.events import DomainEvent, OutboxEntry

AT = datetime(2026, 11, 22, tzinfo=UTC)
INDEXES = {
    "domain_events": {
        "ix_domain_events_type_aggregate": ["event_type", "aggregate_id"],
        "ix_domain_events_causation": ["causation_id"],
    },
    "audit_logs": {"ix_audit_logs_action_target": ["action", "target"]},
}


def rows(count):
    events, audits = [], []
    for i in range(count):
        target = str(uuid5(NAMESPACE_URL, "core-index-target:" + str(i)))
        events.append(
            dict(
                event_id=str(uuid5(NAMESPACE_URL, "core-index-event:" + str(i))),
                event_type="fixture.lookup",
                event_version=1,
                aggregate_type="fixture",
                aggregate_id=target,
                aggregate_version=1,
                occurred_at=AT,
                recorded_at=AT,
                actor="fixture",
                correlation_id=target,
                causation_id=str(uuid5(NAMESPACE_URL, "unrelated-origin")),
                payload={},
            )
        )
        audits.append(
            dict(
                id=str(uuid5(NAMESPACE_URL, "core-index-audit:" + str(i))),
                actor="fixture",
                action="fixture.lookup",
                target=target,
                request_id=target,
                recorded_at=AT,
                changes={},
            )
        )
    return events, audits


def seed(sessions, count):
    events, audits = rows(count)
    with sessions.begin() as db:
        db.execute(insert(DomainEvent), events)
        db.execute(insert(AuditEntry), audits)
        db.execute(
            insert(OutboxEntry), [dict(event_id=e["event_id"], created_at=AT) for e in events[:128]]
        )
    return events, audits


def snapshot(engine):
    result = {}
    with engine.connect() as db:
        for table, key in (
            ("domain_events", "event_id"),
            ("audit_logs", "id"),
            ("event_outbox", "event_id"),
        ):
            values = [
                dict(r)
                for r in db.execute(text(f"SELECT * FROM {table} ORDER BY {key}")).mappings()
            ]
            result[table] = hashlib.sha256(
                json.dumps(values, sort_keys=True, default=str).encode()
            ).hexdigest()
        if engine.dialect.name == "postgresql":
            definitions = db.execute(
                text(
                    "SELECT p.proname,pg_get_functiondef(p.oid) FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid=p.pronamespace "
                    "WHERE n.nspname=current_schema() ORDER BY p.proname"
                )
            ).all()
        else:
            definitions = db.execute(
                text("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")
            ).all()
        result["guards"] = hashlib.sha256(
            json.dumps([tuple(r) for r in definitions]).encode()
        ).hexdigest()
    return result


def assert_indexes(engine, present):
    for table, expected in INDEXES.items():
        actual = {v["name"]: v for v in inspect(engine).get_indexes(table)}
        for name, columns in expected.items():
            assert (name in actual) is present
            if present:
                assert actual[name]["column_names"] == columns and not actual[name]["unique"]


def test_index_only_round_trip_preserves_populated_rows_and_every_guard(settings):
    engine = build_engine(settings.database_url)
    try:
        seed(session_factory(engine), 333)
        head = snapshot(engine)
        assert_indexes(engine, True)
        command.check(Config("alembic.ini"))
        # Later revisions install their own guards. Isolate the index-only step,
        # then independently check that the full upgrade restores those guards.
        command.downgrade(Config("alembic.ini"), "0102")
        original = snapshot(engine)
        assert_indexes(engine, True)
        command.downgrade(Config("alembic.ini"), "0101")
        assert_indexes(engine, False)
        assert snapshot(engine) == original
        command.upgrade(Config("alembic.ini"), "0102")
        assert_indexes(engine, True)
        assert snapshot(engine) == original
        command.upgrade(Config("alembic.ini"), "head")
        assert_indexes(engine, True)
        command.check(Config("alembic.ini"))
        assert snapshot(engine) == head
    finally:
        engine.dispose()


def nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from nodes(child)


def test_native_exact_lookup_plans_use_indexes_with_60000_other_targets(settings, record_property):
    engine = build_engine(settings.database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("Real PostgreSQL custom/generic lookup plans")
    from psycopg import sql

    sessions = session_factory(engine)
    records, _ = seed(sessions, 60128)
    captured = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM domain_events" in statement or "FROM audit_logs" in statement:
            captured.append((statement, dict(parameters)))

    try:
        event.listen(engine, "before_cursor_execute", capture)
        with sessions() as db:
            repo = ClosedLogRepository(db)
            result = repo.inventory(
                ("fixture.lookup",), tuple(e["aggregate_id"] for e in records[:128])
            )
            assert len(result[0]) == len(result[1]) == 128
            assert repo.unreferenced(tuple(e["event_id"] for e in records[:128]))
        event.remove(engine, "before_cursor_execute", capture)
        selected = [
            value for value in captured if "causation_id IN" in value[0] or " LIMIT " in value[0]
        ]
        assert len(selected) == 3
        profiles = []
        with sessions() as db:
            db.execute(text("ANALYZE domain_events"))
            db.execute(text("ANALYZE audit_logs"))
            driver = db.connection().connection.driver_connection
            with driver.cursor() as cursor:
                for i, (statement, parameters) in enumerate(selected):
                    names = []

                    def parameter(match, names=names):
                        name = match.group(1)
                        if name not in names:
                            names.append(name)
                        return "$" + str(names.index(name) + 1)

                    prepared = re.sub(r"%\((\w+)\)s", parameter, statement)
                    types = [
                        "varchar[]"
                        if isinstance(parameters[n], list)
                        else "integer"
                        if isinstance(parameters[n], int)
                        else "varchar"
                        for n in names
                    ]
                    identifier = sql.Identifier("core_lookup_" + str(i))
                    cursor.execute(
                        sql.SQL("PREPARE {} ({}) AS {}").format(
                            identifier, sql.SQL(",".join(types)), sql.SQL(prepared)
                        )
                    )
                    invoke = sql.SQL("EXECUTE {} ({})").format(
                        identifier, sql.SQL(",").join(sql.Literal(parameters[n]) for n in names)
                    )
                    expected = (
                        "ix_audit_logs_action_target"
                        if "FROM audit_logs" in statement
                        else "ix_domain_events_causation"
                        if "causation_id IN" in statement
                        else "ix_domain_events_type_aggregate"
                    )
                    for mode in ("force_custom_plan", "force_generic_plan"):
                        cursor.execute(
                            sql.SQL("SET LOCAL plan_cache_mode={}").format(sql.SQL(mode))
                        )
                        cursor.execute("SET LOCAL statement_timeout='2s'")
                        cursor.execute(sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) {}").format(invoke))
                        plan = cursor.fetchone()[0][0]
                        used = {node.get("Index Name") for node in nodes(plan["Plan"])}
                        assert expected in used and plan["Execution Time"] < 2000
                        profiles.append(
                            {"mode": mode, "index": expected, "server_ms": plan["Execution Time"]}
                        )
                    cursor.execute(sql.SQL("DEALLOCATE {}").format(identifier))
            db.rollback()
        record_property("lookup_plans", profiles)
    finally:
        engine.dispose()
