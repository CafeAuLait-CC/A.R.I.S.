from functools import partial
from typing import Annotated

from fastapi import APIRouter, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from aris.core.contracts import DomainError
from aris.interfaces.slack.assistant_contracts import BRIDGE_PREFIX
from aris.interfaces.slack.service import SlackService
from aris.interfaces.slack.vram_assets import VRAM_ASSET_ROUTE, asset_file


def build_router(service: SlackService, *, assistant_bridge: bool = False) -> APIRouter:
    router = APIRouter(tags=["slack"])

    def reject_ambiguous_signatures(request: Request) -> None:
        if any(
            len(request.headers.getlist(name)) > 1
            for name in (
                "x-slack-request-timestamp",
                "x-slack-signature",
            )
        ):
            raise DomainError("PERMISSION_DENIED", "Ambiguous Slack authentication", 401)

    @router.get(
        (BRIDGE_PREFIX if assistant_bridge else VRAM_ASSET_ROUTE) + "/{filename}",
        include_in_schema=False,
    )
    def vram_bar(filename: str) -> FileResponse:
        if assistant_bridge:
            raise DomainError("NOT_FOUND", "Page not found", 404)
        path = asset_file(filename)
        if path is None:
            raise DomainError("NOT_FOUND", "Unknown static asset", 404)
        return FileResponse(
            path,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def read_body(request: Request) -> bytes:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > service.config.max_body_bytes:
                raise DomainError("PAYLOAD_TOO_LARGE", "Slack request exceeds the body limit", 413)
        return bytes(body)

    @router.post(BRIDGE_PREFIX + "/commands" if assistant_bridge else "/slack/commands")
    async def commands(
        request: Request,
        x_slack_request_timestamp: Annotated[str | None, Header()] = None,
        x_slack_signature: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        reject_ambiguous_signatures(request)
        reply = await run_in_threadpool(
            partial(service.command, assistant_only=assistant_bridge),
            await read_body(request),
            x_slack_request_timestamp,
            x_slack_signature,
            request.state.request_id,
        )
        return JSONResponse(
            reply.payload,
            status_code=reply.status_code,
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(reply.after_ack) if reply.after_ack else None,
        )

    @router.post(BRIDGE_PREFIX + "/events" if assistant_bridge else "/slack/events")
    async def events(
        request: Request,
        x_slack_request_timestamp: Annotated[str | None, Header()] = None,
        x_slack_signature: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        reject_ambiguous_signatures(request)
        reply = await run_in_threadpool(
            partial(service.event, assistant_only=assistant_bridge),
            await read_body(request),
            request.headers.get("content-type", ""),
            x_slack_request_timestamp,
            x_slack_signature,
            request.state.request_id,
        )
        return JSONResponse(
            reply.payload,
            status_code=reply.status_code,
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(reply.after_ack) if reply.after_ack else None,
        )

    return router
