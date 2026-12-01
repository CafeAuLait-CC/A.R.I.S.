"""Transactional PostgreSQL wake hints; durable work remains the source of truth."""

import re
from collections.abc import Callable
from time import monotonic, sleep

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


def notify_database_work(db: Session, channel: str, payload: str) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", channel) or len(payload.encode()) > 256:
        raise ValueError("Database wake hint exceeds its contract")
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_notify(:channel, :payload)"), {"channel": channel, "payload": payload}
        )


class DatabaseWorkListener:
    def __init__(
        self,
        database_url: str,
        channel: str,
        payloads: frozenset[str],
        wake: Callable[[], None],
        *,
        notice: Callable[[str], None] | None = None,
    ) -> None:
        url = make_url(database_url)
        if (
            url.drivername != "postgresql+psycopg"
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", channel)
            or not payloads
            or len(payloads) > 8
            or any(len(v.encode()) > 256 for v in payloads)
        ):
            raise ValueError("Database listener requires a bounded PostgreSQL work scope")
        self._url = url.set(drivername="postgresql").render_as_string(hide_password=False)
        self.channel, self.payloads, self.wake = channel, payloads, wake
        self.notice = notice

    def run(
        self,
        stopping: Callable[[], bool],
        emit: Callable[[dict[str, JsonValue]], None],
    ) -> None:
        import psycopg
        from psycopg import sql

        failures = 0
        while not stopping():
            try:
                with psycopg.connect(
                    self._url,
                    autocommit=True,
                    connect_timeout=5,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=3,
                    application_name="aris-work-listener",
                ) as conn:
                    conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(self.channel)))
                    # LISTEN is established before the durable rescan. Reconnect
                    # recovers hints lost while the connection was unavailable.
                    self.wake()
                    emit(
                        {
                            "state": "database_work_listener_recovered"
                            if failures
                            else "database_work_listener_ready"
                        }
                    )
                    failures = 0
                    while not stopping():
                        for notice in conn.notifies(timeout=0.5, stop_after=1):
                            if notice.channel == self.channel and notice.payload in self.payloads:
                                if self.notice is not None:
                                    self.notice(notice.payload)
                                else:
                                    self.wake()
            except psycopg.Error as error:
                failures += 1
                if failures == 1:
                    emit(
                        {
                            "state": "database_work_listener_retry",
                            "error_type": type(error).__name__,
                        }
                    )
                due = monotonic() + min(60, 2 ** min(failures, 6))
                while not stopping() and monotonic() < due:
                    sleep(min(0.1, max(0, due - monotonic())))
