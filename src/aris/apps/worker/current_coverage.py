"""Source-driven day capture companion: progress drains, otherwise calendar/event waits."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event, Lock

from pydantic import JsonValue
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.current_coverage import build_current_coverage
from aris.core.contracts import DomainError
from aris.core.db_wakeup import DatabaseWorkListener
from aris.modules.lyra.current_coverage_service import (
    CurrentCoverageCoordinator,
    CurrentCoverageRuntimeConfig,
)


class CurrentCoverageRunner:
    def __init__(self, coordinator: CurrentCoverageCoordinator, *, max_steps: int = 4) -> None:
        if type(max_steps) is not int or not len(coordinator.config.nodes) <= max_steps <= 16:
            raise ValueError("Current coverage drain requires a bounded step count")
        self.coordinator, self.clock, self.max_steps = coordinator, coordinator.clock, max_steps
        self.wakeup = Event()
        self.listener: DatabaseWorkListener | None = None

    def notify(self) -> None:
        self.wakeup.set()

    def drain(
        self, stopping: Callable[[], bool] = lambda: False
    ) -> tuple[dict[str, JsonValue], datetime]:
        reports: list[JsonValue] = []
        due: datetime | None = None
        idle = 0
        more = False
        for _ in range(self.max_steps):
            if stopping():
                break
            report = self.coordinator.run_once()
            reports.append(report)
            value = report.get("next_due_at")
            if isinstance(value, str):
                next_due = datetime.fromisoformat(value)
                due = min(due, next_due) if due is not None else next_due
            if report.get("made_progress"):
                idle = 0
                more = True
            else:
                idle += 1
                more = False
                if idle >= len(self.coordinator.config.nodes):
                    break
        else:
            more = idle < len(self.coordinator.config.nodes)
        if more:
            due = self.clock()
        if due is None:
            due = self.clock() + timedelta(days=1)
        return {
            "state": "current_coverage_processed",
            "plans": reports,
            "made_progress": more,
            "next_due_at": due.isoformat(),
            "quota_usage_available": False,
        }, due

    def run(
        self, stopping: Callable[[], bool], emit: Callable[[dict[str, JsonValue]], None]
    ) -> None:
        if self.listener is None:
            self._run(stopping, emit)
            return
        shutdown, output = Event(), Lock()

        def report(value: dict[str, JsonValue]) -> None:
            with output:
                emit(value)

        with ThreadPoolExecutor(max_workers=1) as pool:
            listener = pool.submit(
                self.listener.run, lambda: stopping() or shutdown.is_set(), report
            )
            listener.add_done_callback(lambda _: self.notify())

            def done() -> bool:
                if listener.done():
                    listener.result()
                    return True
                return stopping() or shutdown.is_set()

            try:
                self._run(done, report)
            finally:
                shutdown.set()
                self.notify()
            listener.result()

    def _run(
        self, stopping: Callable[[], bool], emit: Callable[[dict[str, JsonValue]], None]
    ) -> None:
        failures = 0
        previous: object = None
        while not stopping():
            self.wakeup.clear()
            try:
                result, due = self.drain(stopping)
                failures = 0
            except (DomainError, SQLAlchemyError) as error:
                failures += 1
                due = self.clock() + timedelta(seconds=min(60, 2 ** min(failures, 6)))
                result = {
                    "state": "current_coverage_retry",
                    "error_code": error.code
                    if isinstance(error, DomainError)
                    else "DEPENDENCY_UNAVAILABLE",
                    "next_due_at": due.isoformat(),
                    "quota_usage_available": False,
                }
            # Idle snapshots are only emitted on change; the wait performs no SQL.
            signature = (result.get("state"), result.get("plans"), result.get("error_code"))
            if signature != previous or result.get("made_progress"):
                emit(result)
                previous = signature
            if not stopping():
                self.wakeup.wait(max(0, (due - self.clock()).total_seconds()))


def automatic_current_coverage_runner(
    config: CurrentCoverageRuntimeConfig, sessions: sessionmaker[Session], database_url: str
) -> CurrentCoverageRunner:
    runner = CurrentCoverageRunner(
        build_current_coverage(sessions, config), max_steps=max(4, len(config.nodes))
    )
    runner.listener = DatabaseWorkListener(
        database_url, "aris_coverage_progress", frozenset({"changed"}), runner.notify
    )
    return runner
