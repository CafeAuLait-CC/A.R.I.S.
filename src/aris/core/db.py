import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from aris.core.time import natural_week_start_utc

SCHEMA_REVISION = "0099"


class Base(DeclarativeBase):
    pass


def build_engine(url: str, *, pool_size: int = 1) -> Engine:
    if type(pool_size) is not int or not 1 <= pool_size <= 15:
        raise ValueError("Database pool must retain between one and fifteen connections")
    if url.startswith("sqlite"):
        kwargs = {"poolclass": StaticPool} if ":memory:" in url else {}
        engine = create_engine(url, connect_args={"check_same_thread": False}, **kwargs)

        @event.listens_for(engine, "connect")
        def sqlite_foreign_keys(connection: object, _: object) -> None:
            assert isinstance(connection, sqlite3.Connection)
            connection.execute("PRAGMA foreign_keys=ON")
            connection.create_function(
                "aris_week_start", 3, natural_week_start_utc, deterministic=True
            )
            connection.create_function(
                "aris_sha256",
                1,
                lambda value: (
                    hashlib.sha256(value.encode()).hexdigest() if value is not None else None
                ),
                deterministic=True,
            )

        return engine
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=15 - pool_size,
        connect_args={"connect_timeout": 5},
    )


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def commit_owned_transaction(session: Session) -> None:
    """Commit our private session; an interrupted commit must not leak pooled work."""
    connection = session.connection()
    try:
        session.commit()
    except BaseException:
        connection.invalidate()
        raise


@contextmanager
def transaction_savepoint(session: Session) -> Iterator[None]:
    """Protect a write batch; pending owner work can flush before the savepoint."""
    connection = session.connection()
    if connection.dialect.name == "sqlite":
        driver = connection.connection.driver_connection
        if not isinstance(driver, sqlite3.Connection):
            raise RuntimeError("unsupported SQLite transaction driver")
        # sqlite3 legacy mode does not BEGIN for SELECT or SAVEPOINT. Without
        # this, releasing the first savepoint can commit before the owner does.
        if not driver.in_transaction:
            connection.exec_driver_sql("BEGIN")
    with session.begin_nested():
        yield


def check_database(engine: Engine) -> None:
    with engine.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if revision != SCHEMA_REVISION:
            raise RuntimeError("database migration required")
