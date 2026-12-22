"""Finite metadata reads retain all original conflicts and prepared-plan bounds."""

import os
import re
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid5

import pytest
from sqlalchemy import event, insert, select

from aris.core.audit import AuditEntry
from aris.core.child_log_schemas import ChildLogPolicy
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.contracts import DomainError
from aris.core.db import build_engine, session_factory
from aris.core.derived_log_repo import ChildLogRepository, DerivedLogRepository
from aris.core.derived_log_schemas import DerivedLogPolicy
from aris.core.derived_log_service import normal_facts
from aris.core.events import DomainEvent
from aris.core.log_expiry_repo import event_snapshot
from aris.core.progress_log_schemas import ProgressLogScope

NS = UUID("3a24a5d8-25c5-4939-b18a-a2ce5fadabf2")
AT = datetime(2026, 11, 21, tzinfo=UTC)
POLICY = DerivedLogPolicy(
    primary_type="test.derived",
    primary_aggregate="test_derivation",
    anchor_type="test.accepted",
    anchor_aggregate="test_acceptance",
)


def scope():
    return ProgressLogScope(
        id=uuid5(NS, "scope"),
        policy_fingerprint=POLICY.fingerprint,
        aggregate_id="node-a",
        through_version=1,
        before=AT + timedelta(days=1),
        source_evidence_fingerprint="c" * 64,
    )


def pair(index):
    id = str(uuid5(NS, "record-" + str(index)))
    changes = {
        "source_count": 1,
        "request_fingerprint": "a" * 64,
        "result_fingerprint": "b" * 64,
        "candidate_only": True,
    }
    return (
        dict(
            event_id=str(uuid5(NS, "event-" + str(index))),
            event_type=POLICY.primary_type,
            event_version=1,
            aggregate_type=POLICY.primary_aggregate,
            aggregate_id=id,
            aggregate_version=1,
            occurred_at=AT,
            recorded_at=AT,
            actor="actor-a",
            correlation_id="request-" + str(index),
            causation_id=id,
            payload={"record_id": id, "node_id": "node-a", **changes},
        ),
        dict(
            id=str(uuid5(NS, "audit-" + str(index))),
            actor="actor-a",
            action=POLICY.primary_type,
            target=id,
            request_id="request-" + str(index),
            recorded_at=AT,
            changes=changes,
        ),
    )


def plan_nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from plan_nodes(child)


def seed(sessions, events, audits):
    with sessions.begin() as db:
        if events:
            db.execute(insert(DomainEvent), events)
        if audits:
            db.execute(insert(AuditEntry), audits)


def test_anchor_prefilter_keeps_whole_targets_and_vetoes_late_exceptions(settings, monkeypatch):
    from aris.core import derived_log_repo as repo

    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    policy = ChildLogPolicy(
        primary_type="test.child",
        parent_types=("test.observed",),
        exception_types=("test.blocked",),
        anchor_type=POLICY.primary_type,
        context_fingerprint="b" * 64,
    )
    core = ChildLogMaintenance(policy, lambda: ())
    window = scope().model_copy(update={"policy_fingerprint": policy.fingerprint})
    events, audits = map(list, zip(*(pair(i) for i in range(6)), strict=True))
    for i, (e, a) in enumerate(zip(events, audits, strict=True)):
        e["payload"]["group"] = str(i)
        a["changes"] = e["payload"]
    # Different group, same target. Without its audit, the entire target is rejected.
    conflict = {
        **events[0],
        "event_id": str(uuid5(NS, "conflict")),
        "payload": {**events[0]["payload"], "group": "2"},
    }
    events[4]["payload"]["node_id"] = "node-b"
    events[5]["occurred_at"] = window.before
    events.append(conflict)
    for i in (0, 1, 3, 4, 5):
        parent, _ = pair(i + 10)
        events.append({**parent, "event_type": "test.observed", "aggregate_id": "parent-" + str(i)})
    blocked, _ = pair(20)
    events.append(
        {
            **blocked,
            "event_type": "test.blocked",
            "aggregate_id": "parent-1",
            "recorded_at": window.before + timedelta(days=1),
        }
    )
    seed(sessions, events, audits)
    try:
        with sessions() as db:

            def selected():
                return core.candidate_anchors(
                    db,
                    window,
                    field="group",
                    parent="test.observed",
                    target=lambda v: "parent-" + v,
                )

            assert set(selected()) == {"0", "3"}
            facts, rejected = core.facts(db, window, anchor_filter=("group", selected()))
            assert rejected == {events[0]["aggregate_id"]}
            assert {str(f.event.event_id) for f in facts} == {events[i]["event_id"] for i in (0, 3)}
            assert core.facts(db, window, anchor_filter=("group", ())) == ((), frozenset())
            with pytest.raises(ValueError):
                core.facts(db, window, ids=("parent-0",), anchor_filter=("group", ("0",)))
            monkeypatch.setattr(repo, "MAX_PAIRS", 3)
            with pytest.raises(DomainError, match="Anchor selector"):
                selected()
    finally:
        engine.dispose()


def test_original_actor_future_audit_duplicates_and_event_duplicates_still_pin(settings):
    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    events, audits = map(list, zip(*(pair(i) for i in range(5)), strict=True))
    audits[1]["actor"] = "other-actor"
    audits.append(
        {**audits[2], "id": str(uuid5(NS, "future-audit")), "recorded_at": AT + timedelta(days=2)}
    )
    events.append({**events[3], "event_id": str(uuid5(NS, "duplicate-event"))})
    events[4]["recorded_at"] = AT + timedelta(days=2)
    seed(sessions, events, audits)
    with sessions() as db:
        saved_events, saved_audits = DerivedLogRepository(db).inventory(scope(), POLICY)
        assert len(saved_events) == 5 and len(saved_audits) == 5
        assert any(a.recorded_at > scope().before for a in saved_audits)
        primary, anchors = normal_facts(scope(), POLICY, saved_events, saved_audits)
        assert len(primary) == 1 and primary[0].metadata.record_id == UUID(
            events[0]["aggregate_id"]
        )
        assert not anchors
    statements = []

    def observe(conn, cursor, statement, *unused):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        with sessions() as db:
            assert DerivedLogRepository(db).inventory(
                scope().model_copy(update={"aggregate_id": "no-events"}), POLICY
            ) == ([], [])
        assert not any("FROM audit_logs" in s for s in statements)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
        engine.dispose()


def test_sqlite_pages_keep_global_row_and_combined_byte_limits(settings, monkeypatch):
    import aris.core.derived_log_repo as repo

    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    events, audits = map(list, zip(*(pair(i) for i in range(520)), strict=True))
    audits.append({**audits[-1], "id": str(uuid5(NS, "over-global-cap"))})
    seed(sessions, events, audits)
    statements = []

    def observe(conn, cursor, statement, *unused):
        if "FROM audit_logs" in statement:
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    monkeypatch.setattr(repo, "MAX_PAIRS", 260)
    try:
        with sessions() as db, pytest.raises(DomainError, match="Derived audit inventory"):
            DerivedLogRepository(db).inventory(scope(), POLICY)
        assert len(statements) == (1 if engine.dialect.name == "postgresql" else 2)
        monkeypatch.setattr(repo, "MAX_PAIRS", 32768)
        with sessions() as db:
            event_bytes = sum(
                len(event_snapshot(row).model_dump_json().encode())
                for row in db.scalars(select(DomainEvent))
            )
        monkeypatch.setattr(repo, "MAX_BYTES", event_bytes + 1)
        with sessions() as db, pytest.raises(DomainError, match="Derived audit inventory"):
            DerivedLogRepository(db).inventory(scope(), POLICY)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="real prepared custom/generic plan and scale contract",
)
def test_real_prepared_4096_targets_use_hash_or_exact_index_with_60000_other_audits(
    settings, record_property
):
    from psycopg import sql

    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    events, audits = map(list, zip(*(pair(i) for i in range(4096)), strict=True))
    audits.extend(
        dict(
            id=str(uuid5(NS, "noise-" + str(i))),
            actor="actor-a",
            action=POLICY.primary_type,
            target="unrelated-" + str(i),
            request_id="noise",
            recorded_at=AT,
            changes={},
        )
        for i in range(60000)
    )
    seed(sessions, events, audits)
    captured = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        if "FROM audit_logs" in statement and "unnest" in statement:
            captured.append((statement, dict(parameters)))

    event.listen(engine, "before_cursor_execute", observe)
    try:
        with sessions() as db:
            inventory = DerivedLogRepository(db).inventory(scope(), POLICY)
            assert len(inventory[0]) == len(inventory[1]) == 4096
            assert {str(a.id) for a in inventory[1]} == {a["id"] for a in audits[:4096]}
            assert len(captured) == 1
            child = ChildLogRepository(db).inventory(
                scope(), POLICY.types, tuple(e["aggregate_id"] for e in events)
            )
            assert child == inventory and len(captured) == 2
            statement, parameters = captured[0]
            assert "domain_events" not in statement and len(parameters["aggregate_ids"]) == 4096
            child_statement, child_parameters = captured[1]
            assert "domain_events" not in child_statement
            assert len(child_parameters["child_aggregate_ids"]) == 4096
            names = []

            def parameter(match):
                name = match.group(1)
                if name not in names:
                    names.append(name)
                return "$" + str(names.index(name) + 1)

            prepared = re.sub(r"%\((\w+)\)s", parameter, child_statement)
            parameters = child_parameters
            types = [
                "varchar[]"
                if isinstance(parameters[n], list)
                else "integer"
                if isinstance(parameters[n], int)
                else "varchar"
                for n in names
            ]
            db.connection().exec_driver_sql("ANALYZE audit_logs")
            driver = db.connection().connection.driver_connection
            profiles = []
            with driver.cursor() as cursor:
                cursor.execute(
                    sql.SQL("PREPARE inventory_scale ({}) AS {}").format(
                        sql.SQL(",".join(types)), sql.SQL(prepared)
                    )
                )
                invocation = sql.SQL("EXECUTE inventory_scale ({})").format(
                    sql.SQL(",").join(sql.Literal(parameters[n]) for n in names)
                )
                for mode in ("force_custom_plan", "force_generic_plan"):
                    cursor.execute(sql.SQL("SET LOCAL plan_cache_mode = {}").format(sql.SQL(mode)))
                    cursor.execute("SET LOCAL statement_timeout = '5s'")
                    started = monotonic()
                    cursor.execute(sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) {}").format(invocation))
                    value = cursor.fetchone()[0][0]
                    elapsed = monotonic() - started
                    nodes = list(plan_nodes(value["Plan"]))
                    assert value["Plan"]["Actual Rows"] == 4096
                    # Since migration 0102 the planner can also probe the
                    # compound index once per distinct target. An action-only
                    # scan or a repeated scan of the audit table is not enough.
                    hashed = any(n["Node Type"] == "Hash Join" for n in nodes)
                    indexed = any(
                        n.get("Index Name") == "ix_audit_logs_action_target"
                        and "target" in n.get("Index Cond", "")
                        and "action" in n.get("Index Cond", "")
                        and n["Actual Loops"] <= 4096
                        and n["Actual Rows"] <= 1
                        for n in nodes
                    )
                    assert hashed or indexed, [
                        (n["Node Type"], n.get("Index Name"), n["Actual Loops"], n["Actual Rows"])
                        for n in nodes
                    ]
                    assert not any(n.get("Relation Name") == "domain_events" for n in nodes)
                    assert elapsed < 5 and value["Execution Time"] < 5000
                    profiles.append(
                        {
                            "mode": mode,
                            "seconds": round(elapsed, 4),
                            "server_ms": value["Execution Time"],
                            "lookup": "hash" if hashed else "action_target",
                        }
                    )
                cursor.execute(
                    "SELECT custom_plans,generic_plans FROM pg_prepared_statements "
                    "WHERE name='inventory_scale'"
                )
                custom, generic = cursor.fetchone()
                assert custom >= 1 and generic >= 1
                cursor.execute("DEALLOCATE inventory_scale")
            record_property("prepared_profiles", profiles)
            record_property("prepared_custom_uses", custom)
            record_property("prepared_generic_uses", generic)
            db.rollback()
    finally:
        event.remove(engine, "before_cursor_execute", observe)
        engine.dispose()
