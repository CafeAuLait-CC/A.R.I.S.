import argparse
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.responses import Response

from aris import __version__
from aris.apps.api.functional_reads import build_reader as build_functional_read_reader
from aris.apps.composition.m2 import (
    M2RuntimeConfig,
    build_m2_components,
    load_m2_config,
    validate_m2_configuration,
)
from aris.apps.worker.gpu_watches import GpuWatchRuntime
from aris.apps.worker.reminders import ReminderRuntime
from aris.core.config import Settings
from aris.core.contracts import DomainError, ErrorDetail, ErrorResponse
from aris.core.db import SCHEMA_REVISION, build_engine, check_database, session_factory
from aris.core.db_wakeup import notify_database_work
from aris.intelligence.functional import FunctionalReadRuntime
from aris.interfaces.commands.api import build_router as build_command_router
from aris.interfaces.commands.service import UserCommandSurface
from aris.interfaces.identity.api import build_router as build_identity_router
from aris.interfaces.identity.service import IdentityAdminSurface
from aris.interfaces.members.api import build_router as build_member_router
from aris.interfaces.members.api import install_session_transport
from aris.interfaces.members.models import ModelPortal
from aris.interfaces.members.own_quota import OwnQuotaSurface
from aris.interfaces.members.service import MemberPortalSurface
from aris.interfaces.notifications.api import build_router as build_notification_router
from aris.interfaces.notifications.service import NotificationAdminSurface
from aris.interfaces.policy.api import build_router as build_policy_router
from aris.interfaces.policy.portal import PortalPolicySurface
from aris.interfaces.policy.service import PolicyReadSurface
from aris.interfaces.reservations.api import build_router as build_reservation_router
from aris.interfaces.reservations.service import UserReservationSurface
from aris.interfaces.slack.api import build_router as build_slack_router
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.home_reservations import HomeReservationSource
from aris.interfaces.slack.idle_reclaim import SlackIdleRuntime
from aris.interfaces.slack.reservation_drafts import SlackReservationDrafts
from aris.interfaces.slack.reservations import SlackReservationQueries
from aris.interfaces.slack.service import SlackService
from aris.interfaces.slack.usage import SlackUsageQueries
from aris.interfaces.slack.user_commands import SlackCommandAdapter
from aris.interfaces.usage.api import build_router as build_usage_router
from aris.interfaces.usage.service import UsageHistorySurface
from aris.interfaces.web_paths import INTERNAL_PATHS, BrowserPaths
from aris.modules.vega.api import build_router
from aris.modules.vega.live import LiveHub
from aris.modules.vega.live_api import build_live_router
from aris.modules.vega.service import VegaService

logger = logging.getLogger(__name__)


def error_response(request: Request, code: str, message: str, status: int) -> JSONResponse:
    error = ErrorResponse(
        error=ErrorDetail(
            code=code,
            message=message,
            request_id=getattr(request.state, "request_id", str(uuid4())),
        )
    )
    return JSONResponse(
        error.model_dump(), status_code=status, headers={"X-Request-ID": error.error.request_id}
    )


def create_app(
    settings: Settings | None = None,
    slack_settings: SlackSettings | None = None,
    *,
    user_commands: UserCommandSurface | None = None,
    slack_commands: SlackCommandAdapter | None = None,
    user_reservations: UserReservationSurface | None = None,
    slack_reservations: SlackReservationQueries | None = None,
    slack_drafts: SlackReservationDrafts | None = None,
    home_reservations: HomeReservationSource | None = None,
    identity_admin: IdentityAdminSurface | None = None,
    notification_admin: NotificationAdminSurface | None = None,
    usage_history: UsageHistorySurface | None = None,
    policy_sources: PolicyReadSurface | None = None,
    slack_usage: SlackUsageQueries | None = None,
    member_portal: MemberPortalSurface | None = None,
    member_paths: BrowserPaths = INTERNAL_PATHS,
    functional_reads: FunctionalReadRuntime | None = None,
    policy_workspace: PortalPolicySurface | None = None,
    own_quota: OwnQuotaSurface | None = None,
    m2_config: M2RuntimeConfig | None = None,
    model_workspace: ModelPortal | None = None,
    slack_assistant: SlackAssistant | None = None,
    slack_idle: SlackIdleRuntime | None = None,
    personal_reminders: ReminderRuntime | None = None,
    gpu_watches: GpuWatchRuntime | None = None,
) -> FastAPI:
    config = settings or Settings()
    slack_config = slack_settings or SlackSettings()
    if slack_idle is not None and (
        member_portal is None or not slack_config.configured or slack_config.assistant_relay_url
    ):
        raise ValueError("Idle warnings require the authenticated portal and local Slack receiver")
    if gpu_watches is not None and (
        member_portal is None
        or member_portal.gpu_watches is None
        or gpu_watches.service is not member_portal.gpu_watches.service
    ):
        raise ValueError("GPU watches require their matching authenticated portal")
    if personal_reminders is not None and (
        member_portal is None
        or member_portal.reminders is None
        or personal_reminders.service is not member_portal.reminders.service
    ):
        raise ValueError("Personal reminders require their matching authenticated portal")
    if model_workspace is not None and (
        member_portal is None or model_workspace.login is not member_portal.login
    ):
        raise ValueError("Model workspace requires its matching member portal session service")
    if policy_workspace is not None and (
        member_portal is None or policy_workspace.login is not member_portal.login
    ):
        raise ValueError("policy workspace requires its matching member portal session service")
    if own_quota is not None and (
        member_portal is None or own_quota.login is not member_portal.login
    ):
        raise ValueError("Own quota requires its matching member portal session service")
    if (
        functional_reads is not None
        or policy_workspace is not None
        or own_quota is not None
        or model_workspace is not None
    ):
        if member_portal is None:
            raise ValueError("workspace reads require an explicit member portal")
        parts = urlsplit(member_portal.origin)
        if parts.scheme != "https" and not (
            parts.scheme == "http"
            and parts.hostname in {"127.0.0.1", "::1", "localhost", "testserver"}
        ):
            raise ValueError("workspace reads require HTTPS or a local development origin")
    if usage_history is not None:
        if config.environment not in {"development", "test"}:
            raise ValueError("bound usage credentials are development-only")
        usage_history.authenticator.ensure_distinct_credentials(
            [
                config.read_token,
                slack_config.bot_token,
                slack_config.signing_secret,
                *config.agent_tokens(),
            ]
        )
    if policy_sources is not None:
        if config.environment not in {"development", "test"}:
            raise ValueError("bound policy credentials are development-only")
        if (
            policy_sources.draft_commands is not None
            and policy_sources.draft_commands is not user_commands
        ):
            raise ValueError("policy editing requires the same authenticated command surface")
        policy_sources.authenticator.ensure_distinct_credentials(
            [
                config.read_token,
                slack_config.bot_token,
                slack_config.signing_secret,
                *config.agent_tokens(),
            ]
        )
    if m2_config is not None:
        if any(
            surface is not None
            for surface in (
                user_commands,
                slack_commands,
                user_reservations,
                slack_reservations,
                slack_drafts,
                home_reservations,
                identity_admin,
                notification_admin,
                slack_usage,
            )
        ):
            raise ValueError("M2 configuration and explicit command surfaces cannot be combined")
        validate_m2_configuration(config, slack_config, m2_config)
    if slack_commands is not None:
        slack_commands.validate_configuration(slack_config)
    if slack_reservations is not None:
        slack_reservations.validate_configuration(slack_config)
    if slack_usage is not None:
        slack_usage.validate_configuration(slack_config)
    if slack_drafts is not None:
        slack_drafts.validate_configuration(slack_config)
    if home_reservations is not None:
        home_reservations.validate_configuration(slack_config)
    if identity_admin is not None:
        if user_commands is None or identity_admin.commands is not user_commands:
            raise ValueError("identity UI requires the same authenticated command surface")
        identity_admin.validate_workspace(slack_config)
    if user_commands is not None:
        user_commands.validate_configuration(
            config.environment,
            [
                config.read_token,
                *config.agent_tokens(),
            ],
        )
    if notification_admin is not None:
        if user_commands is None or notification_admin.commands is not user_commands:
            raise ValueError("notification UI requires the same authenticated command surface")
        notification_admin.validate_workspace(slack_config)
    if user_reservations is not None:
        user_reservations.validate_configuration(
            config.environment,
            [
                config.read_token,
                *config.agent_tokens(),
                slack_config.bot_token,
                slack_config.signing_secret,
            ],
        )
    engine = build_engine(config.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if model_workspace is not None:
            await model_workspace.executor.start()
        try:
            if personal_reminders is not None:
                await personal_reminders.start()
            if gpu_watches is not None:
                await gpu_watches.start()
            if slack_assistant is not None and slack_assistant.direct is not None:
                await slack_assistant.direct.start()
            if slack_idle is not None:
                await slack_idle.start()
            yield
        finally:
            if slack_idle is not None:
                await slack_idle.close()
            if gpu_watches is not None:
                await gpu_watches.close()
            if personal_reminders is not None:
                await personal_reminders.close()
            if slack_assistant is not None and slack_assistant.direct is not None:
                await slack_assistant.direct.close()
            if model_workspace is not None:
                await model_workspace.close()
            engine.dispose()

    app = FastAPI(title="A.R.I.S.", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    sessions = session_factory(engine)
    components = None
    if m2_config is not None:
        try:
            check_database(engine)
            components = build_m2_components(sessions, config, slack_config, m2_config)
        except Exception:
            engine.dispose()
            raise
        user_commands, slack_commands = components.user_api, components.slack_callbacks
        user_reservations = components.user_reservations
        slack_reservations = components.slack_reservations
        slack_drafts = components.slack_drafts
        home_reservations = components.home_reservations
        identity_admin = components.identity_admin
        notification_admin = components.notification_admin
        slack_usage = components.slack_usage
    app.state.m2 = components
    vega = VegaService(
        sessions,
        config,
        observed=lambda db, node: notify_database_work(db, "aris_gpu_watches", "observed"),
    )
    app.include_router(build_router(vega, config))
    app.state.live_hub = LiveHub()
    app.include_router(build_live_router(app.state.live_hub, config))
    slack_service = SlackService(
        sessions,
        slack_config,
        vega,
        command_adapter=slack_commands,
        reservation_queries=slack_reservations,
        reservation_drafts=slack_drafts,
        home_reservations=home_reservations,
        usage_queries=slack_usage,
        assistant=slack_assistant,
        slack_idle=slack_idle,
    )
    app.include_router(build_slack_router(slack_service))
    if slack_assistant is not None:
        if (
            model_workspace is None
            or slack_assistant.executor is not model_workspace.executor
            or slack_assistant.team_id != slack_config.team_id
            or not slack_config.configured
        ):
            raise ValueError("Slack assistant must use this model runtime")
    if slack_assistant is not None or slack_idle is not None:
        app.include_router(build_slack_router(slack_service, assistant_bridge=True))
    if user_commands is not None:
        app.include_router(
            build_command_router(
                user_commands, prefix=member_paths.commands, cancel_path=member_paths.cancel
            )
        )
    if user_reservations is not None:
        app.include_router(build_reservation_router(user_reservations))
    if identity_admin is not None:
        app.include_router(build_identity_router(identity_admin))
    if notification_admin is not None:
        app.include_router(build_notification_router(notification_admin))
    if usage_history is not None:
        app.include_router(
            build_usage_router(usage_history, member_paths, embedded=member_portal is not None)
        )
    if policy_sources is not None:
        app.include_router(build_policy_router(policy_sources))
    if member_portal is not None:
        if (
            config.environment not in {"development", "test"}
            or member_portal.commands is not user_commands
            or member_portal.usage is not usage_history
        ):
            raise ValueError("member portal requires matching explicit development surfaces")
        app.include_router(
            build_member_router(
                member_portal,
                member_paths,
                workspace_reader=build_functional_read_reader(
                    functional_reads,
                    member_portal.login,
                    handoffs=member_portal.workflow_handoffs,
                    booking_handoffs=member_portal.workflow_booking_handoffs,
                    subscriptions=member_portal.subscriptions,
                )
                if functional_reads is not None
                else None,
                policy_workspace=policy_workspace,
                own_quota=own_quota,
                model_workspace=model_workspace,
            )
        )
        install_session_transport(app, member_portal, member_paths)

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        supplied = request.headers.get("x-request-id", "")
        request.state.request_id = (
            supplied if re.fullmatch(r"[\w.-]{1,128}", supplied, re.ASCII) else str(uuid4())
        )
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        private_query = user_reservations is not None and (
            request.url.path == "/internal/reservations"
            or request.url.path.startswith("/internal/reservations/")
        )
        private_command = user_commands is not None and (
            request.url.path == member_paths.commands
            or request.url.path.startswith(member_paths.commands + "/")
        )
        private_identity = identity_admin is not None and (
            request.url.path == "/internal/identity"
            or request.url.path.startswith("/internal/identity/")
        )
        private_notification = notification_admin is not None and (
            request.url.path == "/internal/notifications"
            or request.url.path.startswith("/internal/notifications/")
        )
        if (
            private_query
            or private_command
            or private_identity
            or private_notification
            or request.url.path == "/slack/commands"
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError) -> JSONResponse:
        return error_response(request, exc.code, exc.message, exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, _: RequestValidationError) -> JSONResponse:
        return error_response(request, "VALIDATION_ERROR", "Invalid request schema", 422)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, _: SQLAlchemyError) -> JSONResponse:
        return error_response(request, "DEPENDENCY_UNAVAILABLE", "Database operation failed", 503)

    @app.exception_handler(HTTPException)
    async def protocol_error(request: Request, exc: HTTPException) -> JSONResponse:
        return error_response(request, "HTTP_ERROR", "Request cannot be served", exc.status_code)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error("request_id=%s failure_type=%s", request.state.request_id, type(exc).__name__)
        return error_response(request, "INTERNAL_ERROR", "Unexpected error", 500)

    @app.get("/health/live", tags=["health"])
    def live() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/health/ready", tags=["health"])
    def ready() -> dict[str, str]:
        try:
            check_database(engine)
        except (SQLAlchemyError, RuntimeError) as exc:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Database migration or access required", 503
            ) from exc
        return {"status": "ready", "schema_revision": SCHEMA_REVISION}

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(
        description="Run the API; M2 requires explicit private configuration"
    )
    parser.add_argument("--m2-config", type=Path)
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration without database access or starting a listener",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if not args.host or any(char.isspace() for char in args.host) or "/" in args.host:
        parser.error("host must be a bind address or hostname")
    if args.check_config:
        try:
            config, slack = Settings(), SlackSettings()
            make_url(config.database_url)
            m2 = load_m2_config(args.m2_config) if args.m2_config is not None else None
            if m2 is not None:
                validate_m2_configuration(config, slack, m2)
            now = datetime.now(UTC)
            overlaps = tuple(
                credential.previous_token
                for credential in config.agent_credentials.values()
                if credential.previous_token is not None
            )
            print(
                json.dumps(
                    {
                        "result": "valid",
                        "scope": "configuration_only",
                        "required_schema": SCHEMA_REVISION,
                        "database_accessed": False,
                        "listener_started": False,
                        "agent_count": len(config.agent_credentials),
                        "token_overlap_count": len(overlaps),
                        "expired_token_overlap_count": sum(
                            item.expires_at <= now for item in overlaps
                        ),
                        "m2_configured": m2 is not None,
                    }
                )
            )
        except (ValueError, OSError, SQLAlchemyError):
            print(
                json.dumps(
                    {
                        "result": "invalid",
                        "scope": "configuration_only",
                        "code": "CONFIGURATION_INVALID",
                        "database_accessed": False,
                        "listener_started": False,
                    }
                )
            )
            raise SystemExit(2) from None
        return
    if args.m2_config is not None:
        uvicorn.run(
            create_app(m2_config=load_m2_config(args.m2_config)),
            host=args.host,
            port=args.port,
            ws_max_size=65536,
            ws_max_queue=2,
        )
        return
    uvicorn.run(
        "aris.apps.api.main:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        ws_max_size=65536,
        ws_max_queue=2,
    )


if __name__ == "__main__":
    main()
