"""Wake on incoming messages or a known retry deadline; never poll an idle inbox."""

import asyncio
import logging
import math

import httpx

from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError
from aris.intelligence.model_executor import ModelExecutor
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.direct_booking import BookingClick
from aris.interfaces.slack.direct_service import DirectDelivery, DirectService, DirectWork
from aris.interfaces.slack.message_transport import send_message_payload, update_message_payload

_LOG = logging.getLogger(__name__)


class DirectRuntime:
    def __init__(
        self,
        service: DirectService,
        executor: ModelExecutor,
        settings: SlackSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        progress_after_seconds: float | None = None,
    ) -> None:
        if service.models is not executor.service or service.team != settings.team_id:
            raise ValueError(
                "Direct runtime must use its matching model executor and Slack workspace"
            )
        if progress_after_seconds is not None and (
            isinstance(progress_after_seconds, bool)
            or not math.isfinite(progress_after_seconds)
            or not 0 < progress_after_seconds <= 5
        ):
            raise ValueError("Direct progress delay must be positive and at most five seconds")
        self.progress_after_seconds = progress_after_seconds
        self.service, self.executor, self.settings, self.transport = (
            service,
            executor,
            settings,
            transport,
        )
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("Direct runtime is already started")
        # The application acquires the model vault's exclusive runtime lock first.
        await asyncio.to_thread(self.service.recover)
        self._wake.set()
        self._task = asyncio.create_task(self._run())

    async def wake(self) -> None:
        self._wake.set()

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def decide_booking(self, click: BookingClick) -> None:
        try:
            summary = self.service.decide_booking(click)
        except DomainError as error:
            _LOG.warning("Booking interaction declined: %s", error.code)
            return
        except Exception as error:
            _LOG.warning("Booking result unavailable: %s", type(error).__name__)
            return
        try:
            update_message_payload(
                self.settings,
                {
                    "channel": click.channel,
                    "text": summary,
                    "blocks": [
                        {"type": "section", "text": {"type": "plain_text", "text": summary}}
                    ],
                    "parse": "none",
                    "link_names": False,
                },
                message_ts=click.ts,
                expected_channel=click.channel,
                transport=self.transport,
            )
        except NotificationDeliveryError as error:
            _LOG.warning("Booking result display unavailable: %s", error.code)

    async def _answer(self, work: DirectWork) -> None:
        try:
            run, _ = await asyncio.to_thread(self.service.models.submit, work.actor, work.request)
            bound = await asyncio.to_thread(self.service.bind_run, work, run)
            if not bound:
                await self.executor.cancel(work.actor, run.id)
                return
            if run.state in {"pending", "running"}:
                if self.service.bookings:
                    self.executor.launch(
                        work.actor, work.owner, run.id, booking=self.service.bookings.tool
                    )
                else:
                    self.executor.launch(work.actor, work.owner, run.id)
                waiting = asyncio.create_task(self.executor.wait(run.id))
                try:
                    if self.progress_after_seconds is None:
                        await waiting
                    else:
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(waiting), self.progress_after_seconds
                            )
                        except TimeoutError:
                            await self._progress(work)
                            await waiting
                finally:
                    if not waiting.done():
                        waiting.cancel()
                        await asyncio.gather(waiting, return_exceptions=True)
            run = await asyncio.to_thread(self.service.models.read_run, work.actor, run.id)
            await asyncio.to_thread(self.service.finish_input, work, run)
        except DomainError as error:
            await asyncio.to_thread(self.service.fail_input, work.identifier, error)

    async def _progress(self, work: DirectWork) -> None:
        try:
            delivery = await asyncio.to_thread(self.service.progress_delivery, work)
            if delivery is not None:
                await self._deliver(delivery)
        except Exception as error:
            # Waiting feedback is optional; it must not stop or retry inference.
            _LOG.warning(
                "slack_direct_progress_unavailable", extra={"error_kind": type(error).__name__}
            )

    async def _deliver(self, delivery: DirectDelivery) -> None:
        try:
            await asyncio.to_thread(self.service.authorize_delivery, delivery)
        except DomainError as error:
            retry = (
                NotificationDeliveryError("AUTHORIZATION_UNAVAILABLE", retryable=True)
                if error.status >= 500
                else None
            )
            await asyncio.to_thread(self.service.finish_delivery, delivery.identifier, error=retry)
            return
        try:
            if delivery.update_ts is None:
                receipt = await asyncio.to_thread(
                    send_message_payload,
                    self.settings,
                    delivery.body,
                    transport=self.transport,
                    expected_channel=delivery.channel,
                )
            else:
                receipt = await asyncio.to_thread(
                    update_message_payload,
                    self.settings,
                    delivery.body,
                    transport=self.transport,
                    expected_channel=delivery.channel,
                    message_ts=delivery.update_ts,
                )
        except NotificationDeliveryError as error:
            await asyncio.to_thread(self.service.finish_delivery, delivery.identifier, error=error)
        else:
            await asyncio.to_thread(self.service.finish_delivery, delivery.identifier, receipt)

    async def step(self) -> bool:
        delivery = await asyncio.to_thread(self.service.claim_delivery)
        if delivery is not None:
            await self._deliver(delivery)
            return True
        work = await asyncio.to_thread(self.service.next_work)
        if isinstance(work, DirectWork):
            await self._answer(work)
        return work is not None

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                while await self.step():
                    pass
                due = await asyncio.to_thread(self.service.next_delivery_at)
                delay = (
                    max(0, (due - self.service.models.clock()).total_seconds())
                    if due is not None
                    else None
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _LOG.warning(
                    "slack_direct_work_unavailable", extra={"error_kind": type(error).__name__}
                )
                # This is a failed work/recovery check, never a periodic idle scan.
                delay = 5
            try:
                if delay is None:
                    await self._wake.wait()
                else:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass
