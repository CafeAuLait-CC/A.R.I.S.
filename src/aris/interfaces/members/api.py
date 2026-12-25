import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from pydantic import Field, JsonValue, RootModel, SecretStr, field_validator, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from aris.core.access.password_schemas import (
    ActivatePasswordInput,
    InvitationInput,
    SetOwnPasswordInput,
    Username,
    normalize_username,
)
from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import SessionGrant, authentication_required
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError, ErrorDetail, ErrorResponse
from aris.interfaces.commands.api import authorization, bounded_input
from aris.interfaces.identity.slack_directory import SlackRosterQuery
from aris.interfaces.members.assets import script_dependencies
from aris.interfaces.members.gpu_watches import GPU_WATCH_MEDIA_TYPE
from aris.interfaces.members.live import PREVIEW_MEDIA_TYPE, PreviewQuery, preview_stream
from aris.interfaces.members.maintenance import MAINTENANCE_MEDIA_TYPE
from aris.interfaces.members.models import MODEL_MEDIA_TYPE, ModelPortal
from aris.interfaces.members.node_access import NODE_ACCESS_MEDIA_TYPE
from aris.interfaces.members.own_quota import OWN_QUOTA_MEDIA_TYPE, OwnQuotaSurface
from aris.interfaces.members.reminders import REMINDER_MEDIA_TYPE
from aris.interfaces.members.report_corrections import CORRECTION_MEDIA_TYPE
from aris.interfaces.members.reservation_admin import ADMIN_RESERVATIONS_MEDIA_TYPE
from aris.interfaces.members.service import (
    GeneralQuery,
    MemberBookingAccess,
    MemberPortalSurface,
    PortalNodeQuery,
)
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE, WorkspaceReader
from aris.interfaces.policy.portal import POLICY_MEDIA_TYPE, PortalPolicySurface
from aris.interfaces.usage.assets import usage_module
from aris.interfaces.usage.service import UsageSession
from aris.interfaces.web_paths import INTERNAL_PATHS, BrowserPaths
from aris.interfaces.workbench import page_shell, stylesheet
from aris.modules.nova.gpu_activity import ActivityQuery
from aris.modules.nova.reservation_calendar import ReservationWeekQuery

RETENTION_MEDIA_TYPE = "application/vnd.aris.retention+json"
HARDWARE_MEDIA_TYPE = "application/vnd.aris.hardware+json"
ACTIVITY_MEDIA_TYPE = "application/vnd.aris.gpu-activity+json"
RESERVATION_WEEK_MEDIA_TYPE = "application/vnd.aris.reservation-week+json"
COOKIE = "aris_member_session"
COOKIE_PATH = "/internal"
ASSETS = Path(__file__).with_name("static")
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


class LoginInput(AccessContract):
    credential: SecretStr | None = Field(default=None, min_length=32, max_length=256, repr=False)
    username: Username | None = None
    password: SecretStr | None = Field(default=None, min_length=1, max_length=128, repr=False)
    remember: bool = Field(default=True, strict=True)

    @field_validator("username", mode="before")
    @classmethod
    def username_normalized(cls, value: str | None) -> str | None:
        return normalize_username(value) if value is not None else None

    @model_validator(mode="after")
    def single_proof(self) -> "LoginInput":
        if not (
            (self.credential is not None and self.username is None and self.password is None)
            or (self.credential is None and self.username is not None and self.password is not None)
        ):
            raise ValueError("enter a username and password")
        return self


class PageInput(AccessContract):
    after: str | None = Field(default=None, min_length=1, max_length=128)
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class LogoutInput(AccessContract):
    others: bool = Field(default=False, strict=True)


def cookie(request: Request) -> str | None:
    headers = request.headers.getlist("cookie")
    if (
        len(headers) > 1
        or sum(
            part.strip().split("=", 1)[0] == COOKIE
            for header in headers
            for part in header.split(";")
        )
        > 1
    ):
        raise DomainError("PERMISSION_DENIED", "Ambiguous session credential", 401)
    return request.cookies.get(COOKIE)


def origin(request: Request, expected: str) -> None:
    if str(request.base_url).rstrip("/") != expected:
        raise DomainError("PERMISSION_DENIED", "This portal origin is not allowed", 403)
    origins = request.headers.getlist("origin")
    if request.method not in ("GET", "HEAD") or origins:
        if origins != [expected]:
            raise DomainError("PERMISSION_DENIED", "A same-origin request is required", 403)
    sites = request.headers.getlist("sec-fetch-site")
    if sites and sites != ["same-origin"] and sites != ["none"]:
        raise DomainError("PERMISSION_DENIED", "Cross-origin requests are not allowed", 403)


def install_session_transport(
    app: FastAPI, surface: MemberPortalSurface, paths: BrowserPaths = INTERNAL_PATHS
) -> None:
    @app.middleware("http")
    async def member_session(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not any(
            request.url.path == prefix or request.url.path.startswith(prefix + "/")
            for prefix in (paths.account, paths.commands, paths.usage)
        ):
            return await call_next(request)
        try:
            raw = cookie(request)
            if raw is not None:
                if request.headers.getlist("authorization"):
                    raise DomainError("PERMISSION_DENIED", "Choose one authentication method", 401)
                origin(request, surface.origin)
                if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in {
                    paths.account + "/login",
                    paths.account + "/invitation",
                    paths.account + "/register",
                    paths.account + "/password-reset",
                }:
                    tokens = request.headers.getlist("x-csrf-token")
                    if len(tokens) != 1:
                        raise DomainError("PERMISSION_DENIED", "The page token is required", 403)
                    await run_in_threadpool(surface.login.current, raw, tokens[0])
                request.state.member_authorization = "Bearer " + raw
            elif request.url.path.startswith(paths.account + "/") and request.method != "GET":
                origin(request, surface.origin)
            return await call_next(request)
        except DomainError as error:
            return JSONResponse(
                ErrorResponse(
                    error=ErrorDetail(
                        code=error.code,
                        message=error.message,
                        request_id=getattr(request.state, "request_id", str(uuid4())),
                    )
                ).model_dump(mode="json"),
                status_code=error.status,
                headers=PAGE_HEADERS,
            )


def build_router(
    surface: MemberPortalSurface,
    paths: BrowserPaths = INTERNAL_PATHS,
    *,
    workspace_reader: WorkspaceReader | None = None,
    policy_workspace: PortalPolicySurface | None = None,
    own_quota: OwnQuotaSurface | None = None,
    model_workspace: ModelPortal | None = None,
) -> APIRouter:
    router = APIRouter(tags=["member-portal"])

    def signed_in(grant: SessionGrant) -> JSONResponse:
        response = JSONResponse({"signed_in": True}, headers=PAGE_HEADERS)
        response.set_cookie(
            COOKIE,
            grant.token.get_secret_value(),
            max_age=grant.max_age,
            path=paths.cookie,
            secure=urlsplit(surface.origin).scheme == "https",
            httponly=True,
            samesite="strict",
        )
        return response

    def peer(request: Request) -> str:
        return request.client.host if request.client is not None else "unknown"

    @router.post(paths.account + "/login")
    async def login(request: Request) -> JSONResponse:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected login query parameters", 422)
        data = await bounded_input(request, LoginInput)
        if data.credential is not None:
            grant = await run_in_threadpool(
                surface.login.login,
                data.credential,
                remember=data.remember,
                request_id=request.state.request_id,
            )
        else:
            assert data.username is not None and data.password is not None
            grant = await run_in_threadpool(
                surface.accounts.login_password,
                data.username,
                data.password,
                remember=data.remember,
                peer=peer(request),
                request_id=request.state.request_id,
            )
        if previous := cookie(request):
            await run_in_threadpool(surface.login.logout, previous)
        return signed_in(grant)

    @router.post(paths.account + "/invitation")
    async def invitation(request: Request) -> JSONResponse:
        data = await bounded_input(request, InvitationInput)
        result = await run_in_threadpool(
            surface.accounts.request_invitation,
            data.username,
            data.purpose,
            peer=peer(request),
            request_id=request.state.request_id,
        )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.account + "/register")
    async def register(request: Request) -> JSONResponse:
        data = await bounded_input(request, ActivatePasswordInput)
        grant = await run_in_threadpool(
            surface.accounts.activate,
            data,
            "activate",
            peer=peer(request),
            request_id=request.state.request_id,
        )
        return signed_in(grant)

    @router.post(paths.account + "/password-reset")
    async def reset_password(request: Request) -> JSONResponse:
        data = await bounded_input(request, ActivatePasswordInput)
        grant = await run_in_threadpool(
            surface.accounts.activate,
            data,
            "reset",
            peer=peer(request),
            request_id=request.state.request_id,
        )
        return signed_in(grant)

    @router.post(paths.account + "/password")
    async def set_password(request: Request) -> JSONResponse:
        data = await bounded_input(request, SetOwnPasswordInput)
        raw = cookie(request)
        if raw is None:
            raise DomainError("PERMISSION_DENIED", "Sign in before setting your password", 401)
        grant = await run_in_threadpool(
            surface.accounts.set_own_password, raw, data, request_id=request.state.request_id
        )
        return signed_in(grant)

    @router.get(paths.account + "/session")
    async def session(request: Request) -> JSONResponse:
        if list(request.query_params.multi_items()) == [("view", "logins")]:
            logins = await run_in_threadpool(surface.login.browser_logins, cookie(request))
            return JSONResponse(logins.model_dump(mode="json"), headers=PAGE_HEADERS)
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected session query parameters", 422)
        raw = cookie(request)
        view = await run_in_threadpool(surface.login.current, raw)
        identity = await run_in_threadpool(surface.members.identity, view.subject)
        if raw is None or view.principal.user_id != identity.user_id:
            raise authentication_required()
        actor = ActorContext(actor_id=identity.user_id, request_id=request.state.request_id)
        reads = asyncio.Semaphore(4)

        async def read[Result](operation: Callable[..., Result], *args: object) -> Result:
            async with reads:
                return await run_in_threadpool(operation, *args)

        async def usage_permissions() -> tuple[UsageSession | None, bool]:
            try:
                return await read(surface.usage.session_for_subject, view.subject), False
            except DomainError as error:
                if error.code not in {"PERMISSION_DENIED", "DEPENDENCY_UNAVAILABLE"}:
                    raise
                return None, error.code == "DEPENDENCY_UNAVAILABLE"

        async def booking_permissions() -> tuple[MemberBookingAccess | None, bool]:
            try:
                return await read(surface.booking_access, identity.user_id), False
            except DomainError as error:
                if error.code not in {
                    "QUOTA_NOT_READY",
                    "POLICY_NOT_SUPPORTED",
                    "DEPENDENCY_UNAVAILABLE",
                }:
                    raise
                # A failed policy read closes booking, not the account or policy repair UI.
                return None, True

        # All navigation grants use this request's authenticated subject. Never
        # share database sessions across workers or cache grants across requests.
        (
            navigation,
            account,
            correction_nodes,
            reminders_available,
            gpu_watch_nodes,
        ) = await asyncio.gather(
            asyncio.gather(
                booking_permissions(),
                usage_permissions(),
                read(own_quota.nodes, actor) if own_quota else asyncio.sleep(0, result=()),
                read(policy_workspace.available, actor)
                if policy_workspace
                else asyncio.sleep(0, result=False),
                read(surface.can_read_reservations, identity.user_id)
                if workspace_reader
                else asyncio.sleep(0, result=False),
                read(surface.reservation_actions, identity.user_id),
            ),
            read(surface.accounts.summary, identity.user_id),
            read(surface.report_corrections.available_nodes, actor)
            if surface.report_corrections
            else asyncio.sleep(0, result=()),
            read(surface.reminders.available_for_session, view)
            if surface.reminders
            else asyncio.sleep(0, result=False),
            read(surface.gpu_watches.nodes_for_session, view)
            if surface.gpu_watches
            else asyncio.sleep(0, result=()),
        )
        (
            booking_state,
            usage_state,
            quota_nodes,
            policy_available,
            reservations,
            actions,
        ) = navigation
        usage_access, usage_unavailable = usage_state
        booking, booking_unavailable = booking_state
        current = await run_in_threadpool(surface.login.current, raw)
        if current.subject != view.subject or current.principal.user_id != identity.user_id:
            raise authentication_required()
        return JSONResponse(
            {
                "actor": identity.model_dump(mode="json"),
                "csrf_token": view.csrf.get_secret_value(),
                "expires_at": view.expires_at.isoformat(),
                "usage_access": usage_access.model_dump(mode="json") if usage_access else None,
                "usage_unavailable": usage_unavailable,
                "nodes": list(surface.node_ids),
                "workspace_namespace": surface.members.administration.namespace.namespace,
                "slack_roster_available": surface.roster_source is not None,
                "live_preview_available": surface.live_preview_origin is not None,
                "workspace_overview_available": workspace_reader is not None,
                "workflow_management_available": workspace_reader is not None
                and identity.role == "admin",
                "reminders_available": reminders_available,
                "scheduled_queries_available": surface.subscriptions is not None
                and reminders_available
                and workspace_reader is not None,
                **({"gpu_watch_nodes": list(gpu_watch_nodes)} if gpu_watch_nodes else {}),
                "model_workspace_available": model_workspace is not None,
                "own_quota_nodes": list(quota_nodes),
                "policy_workspace_available": policy_available,
                "report_correction_nodes": list(correction_nodes),
                "node_reservation_access_available": surface.node_access is not None
                and identity.role == "admin",
                "maintenance_calendar_available": surface.maintenance is not None
                and identity.role == "admin",
                "reservation_administration_available": surface.reservation_administration
                is not None
                and identity.role == "admin",
                "reservation_history_available": reservations,
                "reservation_actions": actions,
                "reservation_booking": booking.model_dump(mode="json") if booking else None,
                "reservation_booking_unavailable": booking_unavailable,
                "retention_nodes": list(surface.retention_status.bindings)
                if surface.retention_status is not None and identity.role == "admin"
                else [],
                "retention_status_available": surface.retention_status is not None
                and identity.role == "admin",
                "account": account.model_dump(mode="json"),
            },
            headers=PAGE_HEADERS,
        )

    @router.post(paths.account + "/logout")
    async def logout(request: Request) -> JSONResponse:
        data = await bounded_input(request, LogoutInput)
        if data.others:
            count = await run_in_threadpool(
                surface.login.logout_others, cookie(request), request_id=request.state.request_id
            )
            return JSONResponse(
                {"signed_out_other_sessions": True, "revoked_count": count}, headers=PAGE_HEADERS
            )
        await run_in_threadpool(
            surface.login.logout, cookie(request), request_id=request.state.request_id
        )
        response = JSONResponse({"signed_out": True}, headers=PAGE_HEADERS)
        response.delete_cookie(
            COOKIE,
            path=paths.cookie,
            secure=urlsplit(surface.origin).scheme == "https",
            httponly=True,
            samesite="strict",
        )
        return response

    @router.post(paths.account + "/directory")
    async def directory(request: Request) -> JSONResponse:
        data = await bounded_input(request, PageInput)
        result = await run_in_threadpool(
            surface.read_directory, authorization(request), data.after, data.limit
        )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.account + "/slack-members")
    async def roster(request: Request) -> JSONResponse:
        data = await bounded_input(request, SlackRosterQuery)
        result = await run_in_threadpool(
            surface.roster, authorization(request), request.state.request_id, data
        )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.account + "/general")
    async def general(request: Request) -> Response:
        if request.headers.getlist("accept") == [ACTIVITY_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected activity parameters", 422)
            selection = await bounded_input(request, ActivityQuery)
            activity = await run_in_threadpool(
                surface.activity, raw, request.state.request_id, selection
            )
            return JSONResponse(
                activity.model_dump(mode="json"),
                headers={**PAGE_HEADERS, "Vary": "Accept"},
                media_type=ACTIVITY_MEDIA_TYPE,
            )
        if request.headers.getlist("accept") == [RETENTION_MEDIA_TYPE]:
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected retention query parameters", 422)
            node = await bounded_input(request, PortalNodeQuery)
            retention = await run_in_threadpool(
                surface.read_retention, authorization(request), node.node_id
            )
            return JSONResponse(
                retention.model_dump(mode="json"),
                headers={**PAGE_HEADERS, "Vary": "Accept"},
                media_type=RETENTION_MEDIA_TYPE,
            )
        if request.headers.getlist("accept") == [HARDWARE_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected hardware query parameters", 422)
            node = await bounded_input(request, PortalNodeQuery)
            hardware = await run_in_threadpool(
                surface.current_hardware, raw, request.state.request_id, node.node_id
            )
            return JSONResponse(
                hardware.model_dump(mode="json"),
                headers={**PAGE_HEADERS, "Vary": "Accept"},
                media_type=HARDWARE_MEDIA_TYPE,
            )
        if request.headers.getlist("accept") == [RESERVATION_WEEK_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if workspace_reader is None:
                raise DomainError("NOT_FOUND", "Reservations are not configured", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected calendar query parameters", 422)
            data_week = await bounded_input(request, ReservationWeekQuery)
            week = await run_in_threadpool(surface.reservation_week, raw, data_week)
            return JSONResponse(
                week.model_dump(mode="json", exclude_none=True),
                headers={**PAGE_HEADERS, "Vary": "Accept"},
                media_type=RESERVATION_WEEK_MEDIA_TYPE,
            )
        if request.headers.getlist("accept") == [GPU_WATCH_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if surface.gpu_watches is None:
                raise DomainError("NOT_FOUND", "GPU watches are not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected GPU watch query parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            gpu_watch_result = await run_in_threadpool(surface.gpu_watches.read, raw, payload.root)
            return JSONResponse(
                gpu_watch_result,
                media_type=GPU_WATCH_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [REMINDER_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if surface.reminders is None:
                raise DomainError("NOT_FOUND", "Personal reminders are not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected reminder query parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            reminder_result = await run_in_threadpool(surface.reminders.read, raw, payload.root)
            return JSONResponse(
                reminder_result,
                media_type=REMINDER_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [OWN_QUOTA_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if own_quota is None:
                raise DomainError("NOT_FOUND", "Own quota is not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected own quota parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            quota_result = await run_in_threadpool(
                own_quota.read, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                quota_result.model_dump(mode="json"),
                media_type=OWN_QUOTA_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [ADMIN_RESERVATIONS_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if surface.reservation_administration is None:
                raise DomainError("NOT_FOUND", "Reservation administration is not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected reservation parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            admin_reservations = await run_in_threadpool(
                surface.reservation_administration.read, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                admin_reservations.model_dump(mode="json"),
                media_type=ADMIN_RESERVATIONS_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [MAINTENANCE_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if surface.maintenance is None:
                raise DomainError("NOT_FOUND", "Maintenance calendar is not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected maintenance parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            calendar_result = await run_in_threadpool(
                surface.maintenance.read, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                calendar_result.model_dump(mode="json"),
                media_type=MAINTENANCE_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [NODE_ACCESS_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if surface.node_access is None:
                raise DomainError("NOT_FOUND", "Node reservation access is not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected node access parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            node_result = await run_in_threadpool(
                surface.node_access.read, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                node_result.model_dump(mode="json"),
                media_type=NODE_ACCESS_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [CORRECTION_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if surface.report_corrections is None:
                raise DomainError("NOT_FOUND", "Report corrections are not enabled", 404)
            if request.query_params:
                raise DomainError(
                    "VALIDATION_ERROR", "Unexpected report correction parameters", 422
                )
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            result = await run_in_threadpool(
                surface.report_corrections.read, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                result.model_dump(mode="json"),
                media_type=CORRECTION_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [POLICY_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if policy_workspace is None:
                raise DomainError("NOT_FOUND", "Policy workspace is not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected policy parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            result = await run_in_threadpool(
                policy_workspace.read, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                result.model_dump(mode="json"),
                media_type=POLICY_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.get("accept") == PREVIEW_MEDIA_TYPE:
            token, csrf = cookie(request), request.headers.get("x-csrf-token")
            if not token or not csrf:
                raise DomainError("PERMISSION_DENIED", "Sign in to start a preview", 401)
            source = surface.live_preview_origin
            if source is None:
                raise DomainError("PREVIEW_UNAVAILABLE", "Live preview is not configured", 503)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected preview parameters", 422)
            query = await bounded_input(request, PreviewQuery)
            actor = await run_in_threadpool(surface.authorize_preview, token, csrf, query.node_ids)
            return StreamingResponse(
                preview_stream(surface, source, token, csrf, query, actor),
                media_type=PREVIEW_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "X-Accel-Buffering": "no"},
            )
        if request.headers.getlist("accept") == [MODEL_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if model_workspace is None:
                raise DomainError("NOT_FOUND", "Model workspace is not enabled", 404)
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected model query parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            result = await model_workspace.operate(raw, request.state.request_id, payload.root)
            return JSONResponse(
                result.model_dump(mode="json"),
                media_type=MODEL_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        if request.headers.getlist("accept") == [WORKSPACE_MEDIA_TYPE]:
            raw = cookie(request)
            if raw is None:
                raise authentication_required()
            if workspace_reader is None:
                raise DomainError("NOT_FOUND", "Workspace overview is not enabled", 404)
            if request.query_params:
                raise DomainError("FUNCTIONAL_INPUT_INVALID", "Unexpected query parameters", 422)
            payload = await bounded_input(request, RootModel[dict[str, JsonValue]])
            result = await run_in_threadpool(
                workspace_reader, raw, request.state.request_id, payload.root
            )
            return JSONResponse(
                result.model_dump(mode="json"),
                media_type=WORKSPACE_MEDIA_TYPE,
                headers={**PAGE_HEADERS, "Vary": "Accept"},
            )
        data = await bounded_input(request, GeneralQuery)
        result = await run_in_threadpool(
            surface.general, authorization(request), request.state.request_id, data
        )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.get(paths.home, response_class=HTMLResponse)
    @router.get(paths.usage_page, response_class=HTMLResponse)
    def page() -> HTMLResponse:
        html = (ASSETS / "index.html").read_text()
        html = html.replace(
            "<!-- usage-module -->",
            f'<section id="usage-module" class="usage-surface" hidden>{usage_module()}</section>',
            1,
        )
        html = paths.render(page_shell(html)).replace(
            "<html ", f'<html data-cancel-path="{paths.cancel}" data-member-sessions="true" ', 1
        )
        return HTMLResponse(
            html,
            headers={
                **PAGE_HEADERS,
                "Content-Security-Policy": PAGE_HEADERS["Content-Security-Policy"]
                + "; img-src data:",
            },
        )

    @router.get(paths.member_assets + "/{name}")
    def asset(name: Literal["members.js", "members.css"]) -> Response:
        source = (ASSETS / name).read_text()
        shared = script_dependencies() if name.endswith(".js") else stylesheet(portrait=True)
        return Response(
            paths.render(shared + "\n" + source),
            media_type="text/javascript" if name.endswith(".js") else "text/css",
            headers=PAGE_HEADERS,
        )

    return router
