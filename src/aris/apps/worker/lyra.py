"""Explicit opt-in runner; never migrate, initialize identities or start other services."""

import json
import select
import signal
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, current_thread, main_thread

from sqlalchemy import Engine
from sqlalchemy.engine import make_url

from aris.apps.composition.lyra import LyraComponents, LyraRuntimeConfig, build_lyra_components
from aris.apps.ops.service_group import ServiceContext
from aris.core.config import Settings
from aris.core.db import build_engine, check_database, session_factory
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod


class _TickStop:
    """A signal handler writes a persistent wakeup without acquiring a Python lock."""

    def __init__(self, reader: socket.socket, writer: socket.socket) -> None:
        self.reader, self.writer = reader, writer
        self.requested = False

    def is_set(self) -> bool:
        return self.requested

    def set(self) -> None:
        self.requested = True
        try:
            self.writer.send(b"\0")
        except BlockingIOError:
            pass  # A full wakeup buffer is already readable.

    def wait(self, timeout: float) -> None:
        if not self.requested:
            select.select([self.reader], [], [], timeout)


@contextmanager
def _stop_after_tick(once: bool) -> Iterator[Event | _TickStop]:
    if once or current_thread() is not main_thread():
        yield Event()
        return
    reader, writer = socket.socketpair()
    try:
        writer.setblocking(False)
        stopping = _TickStop(reader, writer)
        previous = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        try:
            yield stopping
        finally:
            signal.signal(signal.SIGTERM, previous)
    finally:
        reader.close()
        writer.close()


def _existing_target(settings: Settings) -> None:
    url = make_url(settings.database_url)
    if url.drivername == "postgresql+psycopg":
        return
    if url.drivername in {"sqlite", "sqlite+pysqlite"} and settings.environment == "test":
        if url.database and url.database != ":memory:" and Path(url.database).is_file():
            return
    raise ValueError("Lyra recording requires PostgreSQL or an existing test-only SQLite database")


def run_lyra_worker(
    config: LyraRuntimeConfig,
    once: bool = False,
    *,
    settings: Settings | None = None,
    coverage_hints: bool = False,
    context: ServiceContext | None = None,
) -> None:
    config = LyraRuntimeConfig.model_validate(config.model_dump(mode="json"))
    stable = isinstance(config.method, StableResidencyLayoutMethod)
    mode = "lyra-recording-stable" if stable else "lyra-recording"
    if not config.enabled:
        graph = LyraComponents(
            None, config.fingerprint, lambda: datetime.now(UTC), "stable" if stable else "closed"
        )
        print(json.dumps(graph.run_once()), flush=True)
        return
    engine: Engine | None = None
    try:
        settings = settings or Settings()
        _existing_target(settings)
        engine = build_engine(settings.database_url)
        check_database(engine)
        components = build_lyra_components(session_factory(engine), config)
        failures = 0
        remaining = len(config.sources)
        cycle_unsuccessful = False
        with nullcontext(context.stop) if context else _stop_after_tick(once) as stopping:
            if context:
                context.ready.set()
            while not stopping.is_set():
                tick_started_at = datetime.now(UTC)
                tick_started = time.monotonic()
                try:
                    report = (
                        components.run_once(coverage_hints=True)
                        if coverage_hints
                        else components.run_once()
                    )
                    unsuccessful = bool(report["failures"])
                except Exception as error:
                    report = {
                        "mode": mode,
                        "paused": False,
                        "configuration_fingerprint": config.fingerprint,
                        "quota_usage_available": False,
                        "time_window_coverage": "not_assessed",
                        "error_type": type(error).__name__,
                    }
                    unsuccessful = True
                report["tick_started_at"] = tick_started_at.isoformat()
                report["tick_elapsed_ms"] = max(0, round((time.monotonic() - tick_started) * 1000))
                print(json.dumps(report), flush=True)
                if once:
                    cycle_unsuccessful = cycle_unsuccessful or unsuccessful
                    remaining -= 1
                    if remaining == 0:
                        if cycle_unsuccessful:
                            raise SystemExit(1) from None
                        return
                    continue
                failures = min(6, failures + 1) if unsuccessful else 0
                stopping.wait(min(60, config.poll_seconds * 2**failures))
    except Exception as error:
        print(
            json.dumps(
                {
                    "mode": mode,
                    "paused": False,
                    "configuration_fingerprint": config.fingerprint,
                    "quota_usage_available": False,
                    "time_window_coverage": "not_assessed",
                    "error_type": type(error).__name__,
                }
            ),
            flush=True,
        )
        raise SystemExit(1) from None
    finally:
        if engine is not None:
            engine.dispose()
