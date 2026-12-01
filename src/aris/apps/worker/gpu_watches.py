"""Observe committed samples only while an explicitly requested watch is waiting."""

import asyncio
import logging
from datetime import timedelta
from threading import Event

from pydantic import JsonValue

from aris.core.contracts import DomainError
from aris.core.db_wakeup import DatabaseWorkListener
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.modules.gpu_watches.schemas import WAKE_CHANNEL
from aris.modules.gpu_watches.service import GpuWatchService

LOG = logging.getLogger(__name__)


class GpuWatchRuntime:
    def __init__(
        self, service: GpuWatchService, dispatcher: NotificationDispatcher, database_url: str
    ) -> None:
        if dispatcher.service is not service.notifications:
            raise ValueError("GPU watch runtime requires its matching notification service")
        self.service, self.dispatcher = service, dispatcher
        self.stopping = Event()
        self.wakeup = asyncio.Event()
        self.waiting = False
        self.listener = DatabaseWorkListener(
            database_url,
            WAKE_CHANNEL,
            frozenset({"changed", "observed"}),
            self.notify,
            notice=self.notice,
        )
        self.state = "not_started"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._listener: asyncio.Task[None] | None = None

    def notify(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.wakeup.set)

    def notice(self, payload: str) -> None:
        if payload == "changed" or (payload == "observed" and self.waiting):
            self.notify()

    def emit(self, value: dict[str, JsonValue]) -> None:
        if value.get("state") in {
            "database_work_listener_ready",
            "database_work_listener_recovered",
        }:
            self.state = "running"
        elif value.get("state") == "database_work_listener_retry":
            self.state = "reconnecting"
        LOG.info("gpu_watches %s", value.get("state"))

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("GPU watch runtime already started")
        self._loop = asyncio.get_running_loop()
        self.state = "starting"
        self._listener = asyncio.create_task(
            asyncio.to_thread(self.listener.run, self.stopping.is_set, self.emit)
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
                    raise RuntimeError("GPU watch listener stopped")
                tick = await asyncio.to_thread(self.service.tick)
                self.waiting = tick.waiting > 0
                notice = await asyncio.to_thread(self.dispatcher.run_once)
                notification_due = await asyncio.to_thread(self.dispatcher.next_due_at)
                due = min(
                    (v for v in (tick.next_due_at, notification_due) if v is not None), default=None
                )
                failures = 0
                if tick.changed or notice is not None:
                    continue
            except DomainError as error:
                failures += 1
                self.state = "retrying"
                if failures == 1:
                    LOG.warning("gpu_watches retry %s", error.code)
                due = self.service.clock() + timedelta(seconds=min(60, 2 ** min(failures, 6)))
            except Exception:
                self.state = "failed"
                LOG.error("gpu_watches worker unavailable")
                return
            remaining = (due - self.service.clock()).total_seconds() if due is not None else None
            try:
                await asyncio.wait_for(
                    self.wakeup.wait(), timeout=max(1, remaining) if remaining is not None else None
                )
            except TimeoutError:
                pass

    async def close(self) -> None:
        self.stopping.set()
        self.wakeup.set()
        for task in (self._task, self._listener):
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=8)
                except (TimeoutError, DomainError, RuntimeError):
                    task.cancel()
        self.state = "stopped"
