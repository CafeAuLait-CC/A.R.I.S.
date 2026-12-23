"""Only the member listener owns the notice and its signed Slack responses."""

import asyncio
import logging
from datetime import timedelta
from typing import Literal
from uuid import UUID

from aris.core.access.schemas import ExternalSubject
from aris.core.notifications.schemas import TransportReceipt
from aris.modules.nova.idle_reclaim import IdleReclaimService

LOG = logging.getLogger(__name__)


class IdleRuntime:
    def __init__(self, service: IdleReclaimService) -> None:
        self.service = service
        self.stop = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.task is not None:
            raise RuntimeError("Idle worker already started")
        self.task = asyncio.create_task(self.run())

    async def close(self) -> None:
        self.stop.set()
        if self.task:
            await self.task

    def respond(
        self,
        *,
        subject: ExternalSubject,
        notice_id: UUID,
        receipt: TransportReceipt,
        choice: Literal["keep", "extend", "release"],
    ) -> str:
        return self.service.respond(
            subject=subject, notice_id=notice_id, receipt=receipt, choice=choice
        )

    async def run(self) -> None:
        previous = self.service.clock()
        failed = False
        while not self.stop.is_set():
            now = self.service.clock()
            if now - previous > timedelta(seconds=60) or now < previous:
                self.service.available_since = now
            previous = now
            healthy = True
            try:
                for identifier in await asyncio.to_thread(self.service.candidates):
                    if self.stop.is_set():
                        return
                    try:
                        await asyncio.to_thread(self.service.tick, identifier)
                    except Exception as error:
                        healthy = False
                        if not failed:
                            LOG.warning("Idle reservation deferred: %s", type(error).__name__)
            except Exception as error:
                healthy = False
                if not failed:
                    LOG.warning("Idle scan unavailable: %s", type(error).__name__)
                # Only a scan outage affects all cards. Each individual failed
                # transition is rolled back or has no confirmed delivery.
                self.service.available_since = self.service.clock()
            failed = not healthy
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=20)
            except TimeoutError:
                pass
