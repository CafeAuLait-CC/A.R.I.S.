import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from uuid import UUID

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from aris.core.config import Settings
from aris.core.contracts import DomainError
from aris.core.identity import require_agent, require_read
from aris.modules.vega.live import CollectorConnection, LiveHub, Viewer
from aris.modules.vega.live_schemas import (
    LiveFrame,
    LiveHello,
    RelayStatus,
)

logger = logging.getLogger(__name__)


async def preview_events(
    hub: LiveHub, request: Request, key: UUID, viewer: Viewer
) -> AsyncIterator[str]:
    try:
        yield "retry: 3000\n\n"
        while not await request.is_disconnected():
            if not hub.renew(key, viewer):
                return
            snapshot = hub.snapshot()
            yield "event: preview\ndata: " + snapshot.model_dump_json() + "\n\n"
            try:
                await asyncio.wait_for(viewer.changed.get(), timeout=1)
            except TimeoutError:
                pass
    finally:
        hub.close_viewer(key)


async def send_controls(
    socket: WebSocket,
    hub: LiveHub,
    connection: CollectorConnection,
    *,
    authorize: Callable[[], None] | None = None,
) -> None:
    while connection.connected:
        if authorize is not None:
            try:
                authorize()
            except DomainError:
                await socket.close(code=1008)
                return
        await socket.send_text(hub.lease(connection).model_dump_json())
        try:
            await asyncio.wait_for(connection.control.get(), timeout=10)
        except TimeoutError:
            pass
    await socket.close(code=1000)


def build_live_router(hub: LiveHub, settings: Settings) -> APIRouter:
    router = APIRouter()

    async def collector_connection(socket: WebSocket) -> None:
        # Authenticate before upgrading; identities also bind the hello.
        agent_id = socket.query_params.get("agent_id", "")
        node_id = socket.query_params.get("node_id", "")

        def authorize() -> None:
            require_agent(settings, agent_id, node_id, socket.headers.get("x-agent-token"))

        try:
            authorize()
        except DomainError:
            await socket.close(code=1008)
            return
        await socket.accept()
        connection: CollectorConnection | None = None
        sender: asyncio.Task[None] | None = None
        try:
            raw = await asyncio.wait_for(socket.receive_text(), timeout=5)
            if len(raw.encode()) > 2048:
                raise ValueError("preview hello too large")
            hello = LiveHello.model_validate_json(raw)
            if hello.agent_id != agent_id or hello.node_id != node_id:
                raise ValueError("preview identity mismatch")
            authorize()
            connection = hub.attach(hello)
            sender = asyncio.create_task(
                send_controls(socket, hub, connection, authorize=authorize)
            )
            while connection.connected:
                raw = await socket.receive_text()
                if len(raw.encode()) > 65536:
                    raise ValueError("preview frame too large")
                authorize()
                frame = LiveFrame.model_validate_json(raw)
                hub.accept(connection, frame)
        except WebSocketDisconnect:
            pass
        except (DomainError, ValueError, TimeoutError, RuntimeError, KeyError) as exc:
            logger.warning("preview_connection failure_type=%s", type(exc).__name__)
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=1008)
        finally:
            if connection:
                hub.detach(connection)
            if sender:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError, WebSocketDisconnect):
                    await sender

    @router.websocket("/vega/live")
    async def collector_live(socket: WebSocket) -> None:
        await collector_connection(socket)

    @router.get("/internal/live", tags=["live-preview"])
    async def subscribe(request: Request) -> StreamingResponse:
        require_read(settings, request.headers.get("authorization"))
        key, viewer = hub.open_viewer()
        return StreamingResponse(
            preview_events(hub, request, key, viewer),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.get("/internal/live/status", tags=["live-preview-status"])
    async def relay_status(request: Request) -> RelayStatus:
        require_read(settings, request.headers.get("authorization"))
        return hub.relay_status()

    return router
