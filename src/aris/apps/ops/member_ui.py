"""Manual browser listener with an explicit optional model runtime."""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import uvicorn
from pydantic import Field, SecretStr, ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp

from aris.apps.api.main import create_app
from aris.apps.composition.gpu_watches import build_gpu_watch_runtime
from aris.apps.composition.members import (
    MemberRuntimeConfig,
    build_member_components,
    validate_member_configuration,
)
from aris.apps.composition.models import ModelRuntimeConfig, build_model_portal
from aris.apps.composition.portal_policy import policy_command_names
from aris.apps.ops.identity import read_private
from aris.apps.ops.identity_ui import LocalSlackSettings
from aris.apps.ops.service_group import ServiceContext
from aris.apps.worker.idle_reclaim import IdleRuntime
from aris.apps.worker.read_subscriptions import ReadSubscriptionRuntime
from aris.apps.worker.reminders import ReminderRuntime
from aris.core.access.schemas import AccessContract
from aris.core.config import Settings
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.schemas import NotificationLimits
from aris.interfaces.members.live import ControlPreview, dashboard_origin
from aris.interfaces.members.public import PublicPortalBoundary
from aris.interfaces.members.reminders import ReminderPortal
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.client import SlackClient
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.direct_booking import DirectBookings
from aris.interfaces.slack.direct_change import DirectChanges
from aris.interfaces.slack.direct_runtime import DirectRuntime
from aris.interfaces.slack.direct_service import DirectService
from aris.interfaces.slack.idle_reclaim import SlackIdleNoticeTransport
from aris.interfaces.slack.notifications import SlackNotificationTransport
from aris.interfaces.web_paths import INTERNAL_PATHS, PUBLIC_PATHS
from aris.modules.nova.group_booking import GroupBookingCommand
from aris.modules.nova.group_change import GroupChangeCommand
from aris.modules.nova.idle_reclaim import IdleReclaimService
from aris.modules.vega.idle_evidence import VegaIdleEvidence
from aris.modules.vega.target_service import VegaTargetService
from aris.plugins.subscription_runs import ReadSubscriptionRuns
from aris.plugins.subscription_service import ReadSubscriptionService


class LocalMemberConfig(AccessContract):
    environment: Literal["development", "test"]
    database_url: SecretStr = Field(min_length=1, repr=False)
    read_token: SecretStr = Field(min_length=32, repr=False)
    members: MemberRuntimeConfig
    slack: LocalSlackSettings | None = None
    models: ModelRuntimeConfig | None = None

    def settings(self) -> Settings:
        url = make_url(self.database_url.get_secret_value())
        if url.drivername not in {"postgresql+psycopg", "sqlite+pysqlite"} or not url.database:
            raise ValueError("member portal requires an existing persistent database")
        return Settings(
            _env_file=None,
            environment=self.environment,
            database_url=self.database_url.get_secret_value(),
            read_token=self.read_token,
            agent_credentials={},
        )


def build_reminder_runtime(
    portal: ReminderPortal | None,
    slack: SlackSettings,
    database_url: str,
    subscriptions: ReadSubscriptionService | None = None,
) -> ReminderRuntime | None:
    if portal is None:
        return None
    if not slack.configured:
        raise ValueError("Personal reminders require configured Slack delivery")
    runtime = ReminderRuntime(
        portal.service,
        NotificationDispatcher(
            portal.service.notifications,
            NotificationLimits(
                lock_timeout_ms=100,
                statement_timeout_ms=1000,
                transaction_timeout_ms=3000,
                lease_seconds=15,
                max_attempts=3,
                retry_base_seconds=5,
            ),
            SlackNotificationTransport(slack),
        ),
        database_url,
        queries=ReadSubscriptionRuntime(
            ReadSubscriptionRuns(subscriptions),
            NotificationDispatcher(
                subscriptions.notifications,
                NotificationLimits(
                    lock_timeout_ms=100,
                    statement_timeout_ms=1000,
                    transaction_timeout_ms=3000,
                    lease_seconds=15,
                    max_attempts=3,
                    retry_base_seconds=5,
                ),
                SlackNotificationTransport(slack),
            ),
        )
        if subscriptions is not None
        else None,
    )
    portal.delivery_state = lambda: runtime.state
    return runtime


async def serve_portal(server: uvicorn.Server, context: ServiceContext) -> None:
    """Let the shared process own signals and allow ASGI lifespan shutdown to finish."""
    task = asyncio.create_task(server.serve())
    try:
        while not task.done() and not context.stop.is_set():
            if server.started:
                context.ready.set()
            await asyncio.sleep(0.1)
    finally:
        server.should_exit = True
        await task


def main(
    argv: list[str] | None = None,
    *,
    context: ServiceContext | None = None,
    control: ControlPreview | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=53387)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--vega-dashboard-origin", help="Optional loopback Vega dashboard origin")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535 or (args.once and not args.worker):
        parser.error("use an unprivileged port; --once requires --worker")
    engine = None
    try:
        config = read_private(args.config, LocalMemberConfig)
        public = urlsplit(config.members.origin).scheme == "https"
        if not public and config.members.origin != f"http://127.0.0.1:{args.port}":
            raise ValueError("local member origin must match the loopback listener")
        settings = config.settings()
        slack = (
            config.slack.settings()
            if config.slack
            else SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token="")
        )
        validate_member_configuration(settings, slack, config.members)
        if (
            config.models is not None
            and config.models.slack_assistant_user_ids
            and (
                not slack.configured
                or config.members.namespace.provider != "slack"
                or config.members.namespace.namespace != slack.team_id
            )
        ):
            raise ValueError("Slack assistant requires matching configured Slack authentication")
        preview = (
            dashboard_origin(args.vega_dashboard_origin)
            if args.vega_dashboard_origin is not None
            else None
        )
        if preview == f"http://127.0.0.1:{args.port}":
            raise ValueError("Vega dashboard must use a separate listener")
        if args.validate:
            print(
                json.dumps(
                    {
                        "result": "valid",
                        "database_accessed": False,
                        "host": "127.0.0.1",
                        "port": args.port,
                        "commands": [
                            *(
                                [
                                    "reminder.create_own",
                                    "reminder.cancel_own",
                                    "reminder.replace_own",
                                    *(
                                        [
                                            "plugin.create_reminder",
                                            "plugin.create_reminders",
                                            "plugin.cancel_reminder",
                                            "plugin.replace_reminder",
                                            "plugin.create_read_subscription",
                                            "plugin.stop_read_subscription",
                                            "plugin.reschedule_read_subscription",
                                        ]
                                        if config.members.workspace_overview
                                        else []
                                    ),
                                ]
                                if config.members.reminder_user_ids
                                else []
                            ),
                            "identity.manage_members",
                            *(
                                ["gpu_watch.create_own", "gpu_watch.cancel_own"]
                                if config.members.gpu_watch_user_ids
                                else []
                            ),
                            "identity.edit_own_profile",
                            *(
                                [
                                    "plugin.save_read_workflow",
                                    "plugin.change_read_workflow_state",
                                    "plugin.restore_read_workflow",
                                ]
                                if config.members.workspace_overview
                                else []
                            ),
                            *(
                                ["lyra.retry_week_retention"]
                                if config.members.retention_retries
                                else []
                            ),
                            *(
                                ["reservation.cancel", "reservation.release", "reservation.shorten"]
                                if config.members.own_reservation_changes
                                else []
                            ),
                            *(
                                [
                                    "reservation.create",
                                    "reservation.extend",
                                    *(
                                        ["reservation.reschedule"]
                                        if config.members.own_reservation_changes
                                        else []
                                    ),
                                    *(
                                        ["plugin.create_reservation"]
                                        if config.members.workspace_overview
                                        else []
                                    ),
                                ]
                                if config.members.booking is not None
                                else []
                            ),
                            *(
                                ["reservation.admin_cancel", "reservation.admin_release"]
                                if config.members.reservation_administration
                                else []
                            ),
                            *(
                                policy_command_names(config.members.policy_workspace)
                                if config.members.policy_workspace is not None
                                else ()
                            ),
                            *(
                                ["identity.manage_node_reservations"]
                                if config.members.node_reservation_access
                                else []
                            ),
                            *(
                                ["maintenance.publish_calendar"]
                                if config.members.maintenance_administration
                                else []
                            ),
                            *(
                                [
                                    "usage.prepare_report_correction",
                                    "usage.publish_report_correction",
                                    "usage.review_shared_week",
                                    "usage.seal_shared_day",
                                    "usage.cancel_report_correction",
                                ]
                                if config.members.report_correction_plans
                                else []
                            ),
                        ],
                        "autostart": False,
                        "cookie_authentication": True,
                        "public_browser_routes": public,
                        "live_preview_configured": preview is not None,
                    }
                )
            )
            return 0
        url = make_url(settings.database_url)
        if url.drivername == "sqlite+pysqlite" and (
            url.database is None or not Path(url.database).is_file()
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "A migrated persistent database is required", 503
            )
        engine = build_engine(settings.database_url)
        check_database(engine)
        components = build_member_components(
            session_factory(engine), settings, slack, config.members, live_preview_origin=preview
        )
        if control is not None:
            if preview is not None or args.worker:
                raise ValueError("Conflicting preview configuration")
            components.portal.live_preview_origin = control
        if args.worker:
            if context:
                context.ready.set()
            while context is None or not context.stop.is_set():
                try:
                    result = components.worker.run_once()
                    if result is not None:
                        print(
                            json.dumps({"phase": "member_command", "state": result.state}),
                            flush=True,
                        )
                except DomainError as error:
                    print(
                        json.dumps({"phase": "member_command", "error": {"code": error.code}}),
                        file=sys.stderr,
                        flush=True,
                    )
                if args.once:
                    return 0
                if context:
                    context.stop.wait(config.members.poll_seconds)
                else:
                    time.sleep(config.members.poll_seconds)
            return 0
        model_workspace = None
        slack_assistant = None
        if config.models is not None:
            if components.functional_reads is None:
                raise ValueError("Model workspace requires the authorized read-tool runtime")
            model_workspace = build_model_portal(
                config.models,
                components.portal.login,
                components.functional_reads,
                query_workflows=config.members.workspace_overview,
            )
            if config.models.slack_assistant_user_ids:
                if not slack.configured:
                    raise ValueError("Slack assistant requires configured Slack authentication")
                portal_url = config.members.origin + (
                    "/#models" if public else "/internal/members/ui#models"
                )
                direct = (
                    DirectRuntime(
                        DirectService(
                            model_workspace.service,
                            team=slack.team_id,
                            users=config.models.slack_assistant_user_ids,
                            portal_url=portal_url,
                            accept_after=config.models.slack_direct_since,
                            changes=DirectChanges(
                                GroupChangeCommand(
                                    components.reservations,
                                    VegaTargetService(session_factory(engine), settings),
                                ),
                                config.members.confirmation_key,
                            )
                            if config.members.own_reservation_changes
                            and config.members.booking
                            and {
                                "reservation.cancel",
                                "reservation.release",
                                "reservation.shorten",
                                "reservation.extend",
                                "reservation.reschedule",
                            }
                            <= set(components.portal.commands.gateway.allowed)
                            else None,
                            bookings=DirectBookings(
                                GroupBookingCommand(
                                    components.reservations,
                                    VegaTargetService(session_factory(engine), settings),
                                ),
                                config.members.confirmation_key,
                            )
                            if config.members.booking
                            and "reservation.create" in components.portal.commands.gateway.allowed
                            else None,
                        ),
                        model_workspace.executor,
                        slack,
                        progress_after_seconds=1.0,
                    )
                    if config.models.slack_direct_messages
                    else None
                )
                slack_assistant = SlackAssistant(
                    model_workspace.service,
                    model_workspace.executor,
                    SlackClient(slack),
                    team_id=slack.team_id,
                    user_ids=config.models.slack_assistant_user_ids,
                    portal_url=portal_url,
                    direct=direct,
                )
        slack_idle = None
        if (
            config.members.booking
            and config.members.booking.enforcement_runtime
            and config.members.policy_workspace
            and slack.configured
        ):
            sessions = session_factory(engine)
            slack_idle = IdleRuntime(
                IdleReclaimService(
                    sessions,
                    config.members.booking.enforcement_runtime,
                    VegaTargetService(sessions, settings),
                    VegaIdleEvidence(settings.stale_after_seconds),
                    SlackIdleNoticeTransport(slack),
                )
            )
        app: ASGIApp = create_app(
            settings,
            slack,
            user_commands=components.portal.commands,
            usage_history=components.portal.usage,
            member_portal=components.portal,
            member_paths=PUBLIC_PATHS if public else INTERNAL_PATHS,
            functional_reads=components.functional_reads,
            policy_workspace=components.policy_workspace,
            own_quota=components.own_quota,
            model_workspace=model_workspace,
            slack_assistant=slack_assistant,
            slack_idle=slack_idle,
            personal_reminders=build_reminder_runtime(
                components.portal.reminders, slack, settings.database_url, components.subscriptions
            ),
            gpu_watches=build_gpu_watch_runtime(
                components.portal.gpu_watches, slack, settings.database_url
            ),
        )
        if public:
            app = PublicPortalBoundary(
                app,
                config.members.origin,
                args.port,
                slack_assistant_bridge=slack_assistant is not None or slack_idle is not None,
            )
        server_config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=args.port,
            proxy_headers=True,
            forwarded_allow_ips="127.0.0.1,::1",
            access_log=False,
            timeout_graceful_shutdown=5,
        )
        server = uvicorn.Server(server_config)
        if context:
            asyncio.run(serve_portal(server, context))
        else:
            server.run()
        return 0
    except (ValidationError, ValueError, OSError):
        error_info = {
            "code": "CONFIGURATION_ERROR",
            "message": "Private member portal configuration is invalid",
        }
    except DomainError as error:
        error_info = {"code": error.code, "message": error.message}
    except SQLAlchemyError:
        error_info = {
            "code": "DEPENDENCY_UNAVAILABLE",
            "message": "Current database schema is required",
        }
    finally:
        if engine is not None:
            engine.dispose()
    print(json.dumps({"error": error_info}), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
