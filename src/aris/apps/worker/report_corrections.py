"""Wake on committed correction work; no database polling when the queue is empty."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event

from pydantic import JsonValue
from sqlalchemy.exc import SQLAlchemyError

from aris.apps.composition.report_corrections import ReportCorrectionCoordinator
from aris.core.contracts import DomainError
from aris.core.db_wakeup import DatabaseWorkListener


class ReportCorrectionRunner:
    def __init__(self, coordinator: ReportCorrectionCoordinator, database_url: str) -> None:
        self.coordinator, self.clock = coordinator, coordinator.clock
        self.wakeup = Event()
        self.listener = DatabaseWorkListener(
            database_url, "aris_report_corrections", frozenset({"changed"}), self.notify
        )

    def notify(self) -> None:
        self.wakeup.set()

    def run(
        self, stopping: Callable[[], bool], emit: Callable[[dict[str, JsonValue]], None]
    ) -> None:
        shutdown = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            listening = pool.submit(
                self.listener.run, lambda: stopping() or shutdown.is_set(), emit
            )
            listening.add_done_callback(lambda _: self.notify())
            failures = 0
            try:
                while not stopping():
                    if listening.done():
                        listening.result()
                        break
                    self.wakeup.clear()
                    due: datetime | None
                    try:
                        result = self.coordinator.run_once()
                        due = self.coordinator.work.next_due()
                        failures = 0
                        if result["state"] != "idle":
                            emit(result)
                    except (DomainError, SQLAlchemyError) as error:
                        failures += 1
                        emit(
                            {
                                "state": "report_preparation_worker_error",
                                "error_code": error.code
                                if isinstance(error, DomainError)
                                else "DEPENDENCY_UNAVAILABLE",
                                "consecutive_failures": failures,
                            }
                        )
                        if failures >= 3:
                            raise
                        from datetime import timedelta

                        due = self.clock() + timedelta(seconds=30 * failures)
                    if not stopping():
                        self.wakeup.wait(
                            max(0, (due - self.clock()).total_seconds()) if due else None
                        )
            finally:
                shutdown.set()
                self.notify()
            listening.result()
