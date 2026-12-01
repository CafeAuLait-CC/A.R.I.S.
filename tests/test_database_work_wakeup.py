from threading import Event, Thread
from uuid import uuid4

import pytest

from aris.core.db_wakeup import DatabaseWorkListener, notify_database_work


def test_postgresql_work_hints_commit_only_and_idle_listener_does_not_query(client, monkeypatch):
    import psycopg

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL LISTEN/NOTIFY")
    channel = "aris_fixture_" + uuid4().hex
    stop, ready, wake = Event(), Event(), Event()
    statements, connections, emitted, received = [], [], [], []
    connect = psycopg.connect

    class ObservedConnection:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            self.connection.__enter__()
            return self

        def __exit__(self, *args):
            return self.connection.__exit__(*args)

        def execute(self, *args):
            statements.append(str(args[0]))
            return self.connection.execute(*args)

        def notifies(self, **kwargs):
            return self.connection.notifies(**kwargs)

    def observed(*args, **kwargs):
        value = connect(*args, **kwargs)
        # Only wrap the dedicated listener; SQLAlchemy also calls this driver
        # and requires its own complete native connection object.
        if kwargs.get("autocommit") is True and "keepalives_idle" in kwargs:
            connections.append(value)
            return ObservedConnection(value)
        return value

    monkeypatch.setattr(psycopg, "connect", observed)

    def notice(payload):
        received.append(payload)
        wake.set()

    listener = DatabaseWorkListener(
        engine.url.render_as_string(hide_password=False),
        channel,
        frozenset({"matching-plan"}),
        wake.set,
        notice=notice,
    )

    def emit(value):
        emitted.append(value)
        if value["state"].endswith(("ready", "recovered")):
            ready.set()

    thread = Thread(target=listener.run, args=(stop.is_set, emit))
    thread.start()
    try:
        assert ready.wait(5)
        wake.clear()
        with engine.connect() as db:
            transaction = db.begin()
            from sqlalchemy.orm import Session

            with Session(bind=db) as session:
                notify_database_work(session, channel, "matching-plan")
            assert not wake.wait(0.6)
            transaction.rollback()
        assert not wake.wait(0.6)
        with engine.begin() as db:
            with Session(bind=db) as session:
                notify_database_work(session, channel, "foreign-plan")
        assert not wake.wait(0.6)
        with engine.begin() as db:
            with Session(bind=db) as session:
                notify_database_work(session, channel, "matching-plan")
        assert wake.wait(3)
        assert received == ["matching-plan"]
        wake.clear()
        assert not wake.wait(1.1)
        assert len(statements) == 1 and "LISTEN" in statements[0]
        # Break the real socket: reconnect must rescan durable work even when no
        # notification can have been delivered during the interruption.
        ready.clear()
        connections[-1].close()
        assert ready.wait(8) and wake.wait(1)
        assert len(statements) == 2
        assert received == ["matching-plan"], (
            "reconnection always rescans without inventing a notice"
        )
        assert any(v["state"] == "database_work_listener_recovered" for v in emitted)
    finally:
        stop.set()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert all(v.closed for v in connections)


def test_database_work_listener_rejects_unbounded_or_nonpostgres_scope():
    for channel, payloads in (
        ("invalid; SQL", frozenset({"a"})),
        ("valid", frozenset()),
        ("valid", frozenset({"x" * 257})),
    ):
        with pytest.raises(ValueError):
            DatabaseWorkListener("postgresql+psycopg://local/db", channel, payloads, lambda: None)
    with pytest.raises(ValueError):
        DatabaseWorkListener(
            "sqlite+pysqlite:///fixture.db", "valid", frozenset({"a"}), lambda: None
        )
