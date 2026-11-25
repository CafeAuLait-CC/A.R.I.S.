"""Bounded structured reads under the current member portal session."""

from fastapi import APIRouter, Request
from pydantic import JsonValue, RootModel
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from aris.apps.composition.functional_reads import WorkspaceBrief, dispatch_functional_read
from aris.core.access.sessions import LoginSessionService, authentication_required
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolFact
from aris.interfaces.commands.api import bounded_input
from aris.interfaces.members.api import PAGE_HEADERS, cookie

WORKSPACE_READ_PATH = "/internal/members/workspace"


def build_router(
    runtime: FunctionalReadRuntime, login: LoginSessionService, path: str = WORKSPACE_READ_PATH
) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def read(
        token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> ReadToolFact | WorkspaceBrief:
        session = login.current(token)
        actor = ExternalCommandActor(subject=session.subject, request_id=request_id)
        result = dispatch_functional_read(runtime, actor, payload)
        current = login.current(token)
        if (
            current.subject != session.subject
            or current.principal.user_id != session.principal.user_id
        ):
            raise authentication_required()
        return result

    @router.post(path)
    async def functional_read(request: Request) -> JSONResponse:
        token = cookie(request)
        if token is None:
            raise authentication_required()
        if request.query_params:
            raise DomainError("FUNCTIONAL_INPUT_INVALID", "Unexpected query parameters", 422)
        body = await bounded_input(request, RootModel[dict[str, JsonValue]])
        result = await run_in_threadpool(read, token, request.state.request_id, body.root)
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    return router
