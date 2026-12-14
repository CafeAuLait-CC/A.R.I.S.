"""An empty reminder queue sleeps until committed work or its next exact deadline."""

import asyncio
import logging
from datetime import timedelta
from threading import Event
from uuid import uuid4

from pydantic import JsonValue

from aris.apps.worker.read_subscriptions import ReadSubscriptionRuntime
from aris.core.contracts import DomainError
from aris.core.db_wakeup import DatabaseWorkListener
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.scheduler.schemas import SchedulerContext
from aris.modules.reminders.schemas import WAKE_CHANNEL
from aris.modules.reminders.service import ReminderService

LOG = logging.getLogger(__name__)


class ReminderRuntime:
    def __init__(
        self,
        service: ReminderService,
        dispatcher: NotificationDispatcher,
        database_url: str,
        *,
        queries: ReadSubscriptionRuntime | None = None,
    ) -> None:
        if service.scheduler is None or dispatcher.service is not service.notifications:
            raise ValueError("Reminder runtime requires its own scheduler and dispatcher")
        self.service, self.scheduler, self.dispatcher = service, service.scheduler, dispatcher
        self.queries = queries
        self.stopping = Event()
        self.wakeup = asyncio.Event()
        self.listener = DatabaseWorkListener(
            database_url, WAKE_CHANNEL, frozenset({"changed"}), self.notify
        )
        self.state = "not_started"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._listener: asyncio.Task[None] | None = None

    def notify(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.wakeup.set)
        if self.queries is not None:
            self.queries.notify()

    def _emit(self, value: dict[str, JsonValue]) -> None:
        if value.get("state") in {
            "database_work_listener_ready",
            "database_work_listener_recovered",
        }:
            self.state = "running"
        elif value.get("state") == "database_work_listener_retry":
            self.state = "reconnecting"
        LOG.info("personal_reminders %s", value.get("state"))

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("Reminder runtime already started")
        self._loop = asyncio.get_running_loop()
        self.state = "starting"
        if self.queries is not None:
            await self.queries.start()
        self._listener = asyncio.create_task(
            asyncio.to_thread(self.listener.run, self.stopping.is_set, self._emit)
        )
        self._listener.add_done_callback(lambda _: self.notify())
        self._task = asyncio.create_task(self.run())

    async def run(self) -> None:
        failures = 0
        while not self.stopping.is_set():
            self.wakeup.clear()
            try:
                if self._listener is not None and self._listener.done():
                    self._listener.result()
                    raise RuntimeError("Reminder listener stopped")
                tick = await asyncio.to_thread(
                    self.scheduler.run_once, SchedulerContext(request_id="reminder-" + uuid4().hex)
                )
                if tick.state != "idle" and self.queries is not None:
                    self.queries.notify()
                notice = await asyncio.to_thread(self.dispatcher.run_once)
                deadlines = await asyncio.to_thread(
                    lambda: (self.scheduler.next_due_at(), self.dispatcher.next_due_at())
                )
                due = min((value for value in deadlines if value is not None), default=None)
                failures = 0
                if tick.state != "idle" or notice is not None:
                    continue
            except DomainError as error:
                failures += 1
                self.state = "retrying"
                if failures == 1:
                    LOG.warning("personal_reminders retry %s", error.code)
                due = self.service.clock() + timedelta(seconds=min(60, 2 ** min(failures, 6)))
            except Exception:
                self.state = "failed"
                LOG.error("personal_reminders worker unavailable")
                return
            remaining = (due - self.service.clock()).total_seconds() if due is not None else None
            timeout = remaining if remaining is None or remaining > 0 else 1
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=timeout)
            except TimeoutError:
                pass

    async def close(self) -> None:
        self.stopping.set()
        self.wakeup.set()
        if self.queries is not None:
            await self.queries.close()
        for task in (self._task, self._listener):
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=8)
                except (TimeoutError, DomainError, RuntimeError):
                    task.cancel()
        self.state = "stopped"
