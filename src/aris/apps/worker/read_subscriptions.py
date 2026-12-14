"""A companion of the existing reminder runtime, sharing its committed-work listener."""

import asyncio
import logging
from datetime import timedelta
from threading import Event

from aris.core.contracts import DomainError
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.plugins.subscription_runs import ReadSubscriptionRuns

LOG = logging.getLogger(__name__)


class ReadSubscriptionRuntime:
    def __init__(self, runs: ReadSubscriptionRuns, dispatcher: NotificationDispatcher) -> None:
        if dispatcher.service is not runs.service.notifications:
            raise ValueError("Scheduled queries require their own notification scope")
        self.runs, self.dispatcher = runs, dispatcher
        self.stopping = Event()
        self.wakeup = asyncio.Event()
        self.state = "not_started"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None

    def notify(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.wakeup.set)

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("Scheduled query runtime already started")
        self._loop = asyncio.get_running_loop()
        self.state = "running"
        self._task = asyncio.create_task(self.run())

    async def run(self) -> None:
        failures = 0
        while not self.stopping.is_set():
            self.wakeup.clear()
            try:
                outcome = await asyncio.to_thread(self.runs.run_once, self.stopping)
                if self.stopping.is_set():
                    break
                notice = await asyncio.to_thread(self.dispatcher.run_once)
                deadlines = await asyncio.to_thread(
                    lambda: (self.runs.next_due_at(), self.dispatcher.next_due_at())
                )
                due = min((value for value in deadlines if value is not None), default=None)
                failures, self.state = 0, "running"
                if outcome is not None or notice is not None:
                    continue
            except DomainError as error:
                failures += 1
                self.state = "retrying"
                if failures == 1:
                    LOG.warning("scheduled_queries retry %s", error.code)
                due = self.runs.service.now() + timedelta(seconds=min(60, 2 ** min(failures, 6)))
            except Exception:
                self.state = "failed"
                LOG.error("scheduled_queries worker unavailable")
                return
            remaining = (due - self.runs.service.now()).total_seconds() if due is not None else None
            try:
                await asyncio.wait_for(
                    self.wakeup.wait(),
                    timeout=remaining if remaining is None or remaining > 0 else 1,
                )
            except TimeoutError:
                pass

    async def close(self) -> None:
        self.stopping.set()
        self.wakeup.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=12)
            except (TimeoutError, DomainError, RuntimeError):
                self._task.cancel()
        self.state = "stopped"
