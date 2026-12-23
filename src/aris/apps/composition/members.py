"""Opt-in member portal; construction never changes users, grants or schemas."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr, model_validator
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.functional_reads import build_functional_reads
from aris.apps.composition.portal_policy import build_portal_policy
from aris.apps.composition.quota_sources import formal_quota_admission
from aris.apps.composition.reminders import build_reminders
from aris.apps.composition.reservation_booking import (
    PortalBookingConfig,
    validate_booking_authority,
)
from aris.apps.composition.retention_retry import RetryRetentionCommand, report_retention_wakeup
from aris.core.access.admin_schemas import DefineRole, IdentityNamespace, RegistrationRoleGrant
from aris.core.access.administration import AccessAdministrationService
from aris.core.access.directory import AccessDirectoryQueries
from aris.core.access.guards import GuardedAccessService
from aris.core.access.history_service import NodeUserHistoryService
from aris.core.access.member_commands import EditOwnProfileCommand, ManageMembersCommand
from aris.core.access.members import MemberAdministrationService
from aris.core.access.passwords import InvitationSender, PasswordAccountService
from aris.core.access.schemas import AccessContract, AccessScope, Identifier
from aris.core.access.sessions import LoginSessionService, SessionBearerAuthenticator, secret_digest
from aris.core.commands.gateway import UserCommandGateway
from aris.core.commands.gateway_schemas import GatewayLimits
from aris.core.commands.intake import CommandIntakeService
from aris.core.commands.queue_schemas import CommandWorkerLimits, IntakeLimits
from aris.core.commands.service import CommandService
from aris.core.commands.worker import CommandWorker
from aris.core.config import Settings
from aris.core.scheduler.schemas import SchedulerLimits
from aris.core.scheduler.service import SchedulerService, TaskDefinition
from aris.intelligence.functional import FunctionalReadRuntime
from aris.interfaces.commands.auth import BoundSubjectTokens, UserTokenBinding
from aris.interfaces.commands.service import UserCommandSurface
from aris.interfaces.identity.service import IdentityAdminSurface, IdentityQueryLimits
from aris.interfaces.identity.slack_directory import SlackDirectoryClient, SlackDirectoryProvider
from aris.interfaces.members.general_hardware import GeneralHardwareQueries
from aris.interfaces.members.gpu_watches import GpuWatchPortal
from aris.interfaces.members.live import dashboard_origin
from aris.interfaces.members.maintenance import MaintenanceCalendarPortal
from aris.interfaces.members.node_access import NodeReservationAccessPortal
from aris.interfaces.members.own_quota import OwnQuotaSurface
from aris.interfaces.members.reminders import ReminderPortal
from aris.interfaces.members.report_corrections import ReportCorrectionPortal
from aris.interfaces.members.reservation_admin import AdministrativeReservationPortal
from aris.interfaces.members.retention_status import RetentionStatusReader
from aris.interfaces.members.service import MemberPortalSurface
from aris.interfaces.policy.portal import PortalPolicyConfig, PortalPolicySurface
from aris.interfaces.reservations.schemas import ReservationQueryLimits
from aris.interfaces.reservations.service import PersonalReservationQueries
from aris.interfaces.slack.client import SlackClient
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.invitations import SlackInvitationSender
from aris.interfaces.usage.activity_service import ActivityPreviewAccess, ActivityPreviewConfig
from aris.interfaces.usage.combined_weekly import CombinedWeeklyQueries
from aris.interfaces.usage.node_daily import NodeDailyQueries
from aris.interfaces.usage.node_weekly import NodeWeeklyQueries
from aris.interfaces.usage.personal import PersonalUsageQueries
from aris.interfaces.usage.personal_combined_weekly import PersonalCombinedWeeklyQueries
from aris.interfaces.usage.personal_daily import PersonalDailyQueries
from aris.interfaces.usage.personal_monthly import PersonalMonthlyQueries
from aris.interfaces.usage.personal_weekly import PersonalWeeklyQueries
from aris.interfaces.usage.service import UsageHistorySurface
from aris.modules.gpu_watches.commands import CancelGpuWatchCommand, CreateGpuWatchCommand
from aris.modules.gpu_watches.service import GpuWatchService
from aris.modules.lyra.activity_preview_service import ActivityPreviewService
from aris.modules.lyra.general_usage import GeneralUsageService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.session_occupancy_service import SessionOccupancyService
from aris.modules.lyra.week_retention_work_schemas import RetentionStatusBinding
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.lyra.weekly_report_service import WeeklyReportReader
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.administration import ReservationAdministrationService
from aris.modules.nova.availability import AvailabilityService
from aris.modules.nova.commands import (
    CancelReservationCommand,
    CreateReservationCommand,
    ExtendReservationCommand,
    ReleaseReservationCommand,
    RescheduleReservationCommand,
    ShortenReservationCommand,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.extension import ReservationExtensionService
from aris.modules.nova.maintenance_commands import PublishMaintenanceCalendarCommand
from aris.modules.nova.maintenance_schemas import MAINTENANCE_PERMISSION
from aris.modules.nova.maintenance_service import (
    MaintenanceCalendarReader,
    MaintenanceCalendarService,
)
from aris.modules.nova.node_access_commands import ManageNodeReservationAccessCommand
from aris.modules.nova.node_access_service import CAPABILITIES, NodeReservationAccessService
from aris.modules.nova.report_correction_commands import (
    CancelReportCorrectionCommand,
    PrepareReportCorrectionCommand,
    PublishReportCorrectionCommand,
    ReviewSharedWeekCommand,
)
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.report_publication_service import ReportPublicationService
from aris.modules.nova.report_shared_day_command import SealReportSharedDayCommand
from aris.modules.nova.reservation_admin_commands import (
    CancelWorkspaceReservationCommand,
    ReleaseWorkspaceReservationCommand,
)
from aris.modules.nova.reservation_admin_queries import (
    AdministrativeReservationQueries,
    ReservationAdministrationBoundary,
)
from aris.modules.nova.reservation_admin_schemas import ADMIN_RESERVATION_PERMISSIONS
from aris.modules.nova.reservation_service import ReservationService
from aris.modules.nova.weekly_plan_reader import WeeklyPlanReader
from aris.modules.reminders.commands import (
    CancelReminderCommand,
    CreateReminderCommand,
    ReplaceReminderCommand,
)
from aris.modules.reminders.schemas import PERMISSION as REMINDER_PERMISSION
from aris.modules.vega.activity_service import VegaNodeActivity
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations
from aris.modules.vega.scope_service import VegaNodeScopes
from aris.modules.vega.service import VegaService
from aris.modules.vega.target_service import VegaTargetService
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from aris.modules.vega.usage_span import VegaUsageSpans
from aris.plugins.booking_handoff_commands import CreateWorkflowBookingCommand
from aris.plugins.booking_handoffs import WorkflowBookingHandoffs
from aris.plugins.handoff_commands import (
    CreateWorkflowReminderCommand,
    CreateWorkflowRemindersCommand,
)
from aris.plugins.registry_commands import (
    ChangeReadWorkflowStateCommand,
    RestoreReadWorkflowCommand,
    SaveReadWorkflowCommand,
)
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.reminder_change_commands import ChangeWorkflowReminderCommand
from aris.plugins.reminder_handoffs import WorkflowReminderHandoffs
from aris.plugins.subscription_commands import ReadSubscriptionCommand
from aris.plugins.subscription_service import ReadSubscriptionService
from aris.plugins.subscription_sources import SubscriptionSources

PORTAL_ROLES = (
    DefineRole(
        name="admin",
        permissions=(
            "identity.manage",
            "identity.edit_profile",
            REMINDER_PERMISSION,
            "usage.read_own",
            "usage.read_all",
            "usage.read_general",
            "usage.correct_reports",
            MAINTENANCE_PERMISSION,
            *ADMIN_RESERVATION_PERMISSIONS,
        ),
    ),
    DefineRole(
        name="member",
        permissions=(
            "identity.edit_profile",
            "usage.read_own",
            "usage.read_general",
            REMINDER_PERMISSION,
        ),
    ),
)


class MemberRuntimeConfig(AccessContract):
    namespace: IdentityNamespace
    node_ids: tuple[Identifier, ...] = Field(min_length=1, max_length=8)
    reminder_user_ids: tuple[Identifier, ...] = Field(default=(), max_length=64)
    gpu_watch_user_ids: tuple[Identifier, ...] = Field(
        default=(), max_length=64, exclude_if=lambda value: not value
    )
    origin: str = "http://127.0.0.1:53387"
    user_tokens: tuple[UserTokenBinding, ...] = Field(
        default=(), max_length=128, repr=False, exclude_if=lambda value: not value
    )
    password_only: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    confirmation_key: SecretStr = Field(min_length=32, max_length=512, repr=False)
    confirmation_key_id: str = Field(default="members-development", pattern=r"^[A-Za-z0-9_.-]+$")
    confirmation_ttl_seconds: int = Field(default=300, ge=30, le=900, strict=True)
    gateway_limits: GatewayLimits = Field(
        default_factory=lambda: GatewayLimits(
            lock_timeout_ms=50, statement_timeout_ms=100, transaction_timeout_ms=200
        )
    )
    intake_limits: IntakeLimits = Field(
        default_factory=lambda: IntakeLimits(
            lock_timeout_ms=100,
            statement_timeout_ms=500,
            transaction_timeout_ms=1000,
            max_queue_delay_seconds=300,
            max_pending_commands=100,
        )
    )
    worker_limits: CommandWorkerLimits = Field(
        default_factory=lambda: CommandWorkerLimits(
            lock_timeout_ms=500,
            statement_timeout_ms=3000,
            transaction_timeout_ms=5000,
            lease_seconds=15,
            max_attempts=3,
            retry_base_seconds=1,
        )
    )
    poll_seconds: float = Field(default=1, ge=0.1, le=60)
    activity_preview: ActivityPreviewConfig | None = None
    coverage_plan_ids: tuple[UUID, ...] = Field(default=(), max_length=8)
    historical_coverage_plan_ids: tuple[UUID, ...] = Field(default=(), max_length=8)
    combined_weekly_reports: bool = Field(default=False, strict=True)
    personal_node_snapshots: bool = Field(default=False, strict=True)
    session_occupancy: bool = False
    workspace_overview: bool = Field(default=False, strict=True)
    own_reservation_changes: bool = Field(default=False, strict=True)
    booking: PortalBookingConfig | None = None
    node_reservation_access: bool = Field(default=False, strict=True)
    maintenance_administration: bool = Field(default=False, strict=True)
    reservation_administration: bool = Field(default=False, strict=True)
    policy_workspace: PortalPolicyConfig | None = None
    report_correction_plans: tuple[CoverageScheduleDefinition, ...] = Field(
        default=(), max_length=8
    )
    retention_status: tuple[RetentionStatusBinding, ...] = Field(default=(), max_length=8)
    retention_retries: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def fixed_namespace_and_origin(self) -> "MemberRuntimeConfig":
        if self.password_only == bool(self.user_tokens):
            raise ValueError("Choose password-only login or explicit legacy login bindings")
        if len(set(self.gpu_watch_user_ids)) != len(self.gpu_watch_user_ids) or not set(
            self.gpu_watch_user_ids
        ) <= set(self.reminder_user_ids):
            raise ValueError(
                "GPU watches require distinct members within the personal reminder scope"
            )
        if self.reminder_user_ids and (
            self.namespace.provider != "slack"
            or len(set(self.reminder_user_ids)) != len(self.reminder_user_ids)
        ):
            raise ValueError("Personal reminders require distinct Slack users")
        corrections = self.report_correction_plans
        if len({plan.id for plan in corrections}) != len(corrections) or any(
            not plan.daily_rollups
            or plan.calendar.scope.id not in self.node_ids
            or plan.id not in (*self.coverage_plan_ids, *self.historical_coverage_plan_ids)
            for plan in corrections
        ):
            raise ValueError("Report corrections require configured readable daily node plans")
        if self.policy_workspace is not None and (
            self.policy_workspace.publication.review.namespace != self.namespace
            or any(
                node.node_id not in self.node_ids
                for node in self.policy_workspace.publication.review.approval.history.nodes
            )
        ):
            raise ValueError("policy workspace must use this portal namespace and nodes")
        if self.booking is not None and not self.own_reservation_changes:
            raise ValueError("Portal booking requires the owner reservation interface")
        if self.node_reservation_access and self.booking is None:
            raise ValueError("Node access administration requires the shared booking runtime")
        if self.reservation_administration and not self.workspace_overview:
            raise ValueError("Reservation administration requires the workspace overview")
        if self.maintenance_administration and (
            self.booking is None or not self.booking.maintenance_calendar
        ):
            raise ValueError("Maintenance administration requires shared persistent calendar reads")
        if self.own_reservation_changes and not self.workspace_overview:
            raise ValueError("Reservation changes require the personal workspace overview")
        if (
            (self.retention_retries and not self.retention_status)
            or (
                self.retention_retries
                and any(not v.automatic_configured for v in self.retention_status)
            )
            or (self.retention_retries and sum(len(v.plan_ids) for v in self.retention_status) > 8)
            or len({item.source.node_id for item in self.retention_status})
            != len(self.retention_status)
            or any(item.source.node_id not in self.node_ids for item in self.retention_status)
            or len({id for item in self.retention_status for id in item.plan_ids})
            != sum(len(item.plan_ids) for item in self.retention_status)
        ):
            raise ValueError("Retention status requires distinct plans inside portal nodes")
        readable = (*self.coverage_plan_ids, *self.historical_coverage_plan_ids)
        if (
            len(set(readable)) != len(readable)
            or len(readable) > 8
            or (self.historical_coverage_plan_ids and not self.coverage_plan_ids)
        ):
            raise ValueError("coverage plan IDs must be unique")
        if self.combined_weekly_reports and not 2 <= len(self.node_ids) == len(
            self.coverage_plan_ids
        ):
            raise ValueError("combined weekly reports require one configured plan for each node")
        parts = urlsplit(self.origin)
        if (
            self.namespace.provider != "slack"
            or len(set(self.node_ids)) != len(self.node_ids)
            or parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.path
            or parts.query
            or parts.fragment
            or self.origin != self.origin.rstrip("/")
        ):
            raise ValueError("member portal requires a fixed Slack namespace and exact origin")
        if parts.scheme == "http" and parts.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
            "testserver",
        }:
            raise ValueError("HTTP sessions are restricted to explicit local development")
        if self.activity_preview and any(
            source.node_id not in self.node_ids for source in self.activity_preview.sources
        ):
            raise ValueError("archive source is outside the portal nodes")
        return self


def validate_member_configuration(
    settings: Settings, slack: SlackSettings, config: MemberRuntimeConfig
) -> BoundSubjectTokens | None:
    if settings.environment not in {"test", "development"}:
        raise ValueError("bound member login is development-only")
    if config.reminder_user_ids and settings.environment != "test" and not slack.configured:
        raise ValueError("Personal reminders require configured Slack delivery")
    if config.booking is not None:
        validate_booking_authority(
            config.booking, config.namespace, require_reference=settings.environment != "test"
        )
    formal = (
        config.policy_workspace.enforcement_runtime if config.policy_workspace is not None else None
    )
    booking_formal = config.booking.enforcement_runtime if config.booking is not None else None
    if formal != booking_formal:
        raise ValueError("Portal policy workspace and booking must share their formal runtime")
    if formal is not None and (
        config.worker_limits.transaction_timeout_ms < 20000
        or config.worker_limits.lease_seconds < 45
    ):
        raise ValueError(
            "Formal quota requires a bounded 20-second worker budget and 45-second lease"
        )
    if config.report_correction_plans and (
        config.worker_limits.transaction_timeout_ms < 12000
        or config.worker_limits.lease_seconds < 30
    ):
        raise ValueError(
            "Report preparation requires a 12-second command budget and 30-second lease"
        )
    if config.node_reservation_access and (
        config.worker_limits.transaction_timeout_ms < 16000
        or config.worker_limits.lease_seconds < 30
    ):
        raise ValueError("Node access requires a 16-second command budget and 30-second lease")
    if config.maintenance_administration and (
        config.worker_limits.transaction_timeout_ms < 12000
        or config.worker_limits.lease_seconds < 30
    ):
        raise ValueError(
            "Maintenance administration requires a 12-second budget and 30-second lease"
        )
    if config.reservation_administration and (
        config.worker_limits.transaction_timeout_ms < 12000
        or config.worker_limits.lease_seconds < 30
    ):
        raise ValueError(
            "Reservation administration requires a 12-second budget and 30-second lease"
        )
    reserved = [
        settings.read_token,
        slack.bot_token,
        slack.signing_secret,
        config.confirmation_key,
        *settings.agent_tokens(),
    ]
    if any(
        hmac.compare_digest(
            config.confirmation_key.get_secret_value().encode(), token.get_secret_value().encode()
        )
        for token in reserved
        if token is not config.confirmation_key
    ):
        raise ValueError("confirmation key must be independent")
    auth = (
        BoundSubjectTokens(config.user_tokens, reserved_tokens=reserved)
        if config.user_tokens
        else None
    )
    if auth is not None and any(
        (subject.provider, subject.namespace)
        != (config.namespace.provider, config.namespace.namespace)
        for _, subject in auth.bindings
    ):
        raise ValueError("login credentials require the configured workspace")
    if slack.configured and slack.team_id != config.namespace.namespace:
        raise ValueError("Slack workspace differs from the member namespace")
    return auth


@dataclass(frozen=True)
class MemberComponents:
    reservations: ReservationService
    portal: MemberPortalSurface
    worker: CommandWorker
    functional_reads: FunctionalReadRuntime | None = None
    policy_workspace: PortalPolicySurface | None = None
    own_quota: OwnQuotaSurface | None = None
    subscriptions: ReadSubscriptionService | None = None


def build_member_components(
    sessions: sessionmaker[Session],
    settings: Settings,
    slack: SlackSettings,
    config: MemberRuntimeConfig,
    *,
    directory_provider: SlackDirectoryProvider | None = None,
    invitation_sender: InvitationSender | None = None,
    clock: Callable[[], datetime] | None = None,
    live_preview_origin: str | None = None,
) -> MemberComponents:
    bindings = validate_member_configuration(settings, slack, config)
    if live_preview_origin is not None:
        live_preview_origin = dashboard_origin(live_preview_origin)
    all_permissions = tuple(
        sorted(
            {permission for role in PORTAL_ROLES for permission in role.permissions}
            | (set(CAPABILITIES) if config.node_reservation_access else set())
        )
    )
    administration = AccessAdministrationService(
        sessions,
        config.namespace,
        scopes=VegaNodeScopes(sessions),
        permission_catalog=all_permissions,
        registration_roles=(
            RegistrationRoleGrant(role_name="member", scope=AccessScope(type="global", id="*")),
        ),
        clock=clock,
    )
    login = LoginSessionService(
        sessions,
        config.namespace,
        {digest.hex(): subject for digest, subject in bindings.bindings} if bindings else {},
        password_only=config.password_only,
        reserved_digests=tuple(
            secret_digest(token.get_secret_value())
            for token in (
                settings.read_token,
                slack.bot_token,
                slack.signing_secret,
                config.confirmation_key,
                *settings.agent_tokens(),
            )
        ),
        clock=clock,
    )
    authentication = SessionBearerAuthenticator(login)
    manager = MemberAdministrationService(administration, login, PORTAL_ROLES)
    targets = VegaTargetService(sessions, settings, clock=clock)
    quota = formal_quota_admission(
        sessions,
        targets,
        config.booking.enforcement_runtime if config.booking else None,
        clock=clock,
    )
    availability = AvailabilityService(
        sessions,
        targets,
        rules=config.booking.rules if config.booking else None,
        rules_reader=quota,
        maintenance=config.booking.maintenance if config.booking else (),
        maintenance_reader=MaintenanceCalendarReader(config.namespace, clock=clock)
        if config.booking and config.booking.maintenance_calendar
        else None,
        clock=clock,
    )
    reservations = ReservationService(sessions, availability, clock=clock, quota_admission=quota)
    definitions = [
        ManageMembersCommand(manager),
        EditOwnProfileCommand(manager),
    ]
    workflows = None
    if config.workspace_overview:
        workflows = ReadWorkflowRegistry(
            sessions, config.namespace, **({"clock": clock} if clock is not None else {})
        )
        definitions.extend(
            (
                SaveReadWorkflowCommand(workflows),
                ChangeReadWorkflowStateCommand(workflows),
                RestoreReadWorkflowCommand(workflows),
            )
        )
    reminders = (
        build_reminders(sessions, config.namespace, config.reminder_user_ids, clock=clock)
        if config.reminder_user_ids
        else None
    )
    workflow_handoffs = None
    workflow_booking_handoffs = None
    gpu_watches = (
        GpuWatchService(
            sessions,
            config.namespace,
            config.gpu_watch_user_ids,
            config.node_ids,
            VegaNodeActivity(settings, **({"clock": clock} if clock is not None else {})),
            **({"clock": clock} if clock is not None else {}),
        )
        if config.gpu_watch_user_ids
        else None
    )
    if gpu_watches is not None:
        definitions.extend((CreateGpuWatchCommand(gpu_watches), CancelGpuWatchCommand(gpu_watches)))
    if reminders is not None:
        definitions.extend(
            (
                CreateReminderCommand(reminders),
                CancelReminderCommand(reminders),
                ReplaceReminderCommand(reminders),
            )
        )
        if workflows is not None:
            workflow_handoffs = WorkflowReminderHandoffs(
                workflows, reminders, config.confirmation_key, clock=clock
            )
            definitions.extend(
                (
                    CreateWorkflowReminderCommand(workflow_handoffs),
                    CreateWorkflowRemindersCommand(workflow_handoffs),
                    ChangeWorkflowReminderCommand(workflow_handoffs.changes, "cancel"),
                    ChangeWorkflowReminderCommand(workflow_handoffs.changes, "replace"),
                )
            )
    if config.retention_retries:
        definitions.append(
            RetryRetentionCommand(
                WeekRetentionWorkService(
                    sessions,
                    tuple(id for binding in config.retention_status for id in binding.plan_ids),
                    enabled=True,
                    clock=clock,
                ),
                config.retention_status,
            )
        )
    if config.own_reservation_changes:
        definitions.extend(
            (
                CancelReservationCommand(reservations),
                ReleaseReservationCommand(reservations),
                ShortenReservationCommand(reservations),
            )
        )
    if config.booking is not None:
        changes = ReservationExtensionService(
            sessions, availability, clock=clock, quota_admission=quota
        )
        definitions.extend(
            (CreateReservationCommand(reservations), ExtendReservationCommand(changes))
        )
        if config.own_reservation_changes:
            definitions.append(RescheduleReservationCommand(changes))
        if workflows is not None:
            workflow_booking_handoffs = WorkflowBookingHandoffs(
                workflows, reservations, config.confirmation_key, clock=clock
            )
            definitions.append(CreateWorkflowBookingCommand(workflow_booking_handoffs))
    reservation_administration = None
    if config.reservation_administration:
        boundary = ReservationAdministrationBoundary(
            sessions, config.namespace, targets, config.node_ids
        )
        admin_reservations = ReservationAdministrationService(
            sessions, clock=reservations.clock, boundary=boundary
        )
        definitions.extend(
            (
                CancelWorkspaceReservationCommand(admin_reservations),
                ReleaseWorkspaceReservationCommand(admin_reservations),
            )
        )
        admin_queries = AdministrativeReservationQueries(
            boundary,
            config.booking.maintenance if config.booking else (),
            persistent_maintenance=config.booking.maintenance_calendar if config.booking else False,
            clock=clock,
        )
        reservation_administration = AdministrativeReservationPortal(login, admin_queries)
    policy = (
        build_portal_policy(sessions, login, config.policy_workspace, clock=clock)
        if config.policy_workspace is not None
        else None
    )
    if policy is not None:
        definitions.extend(policy.commands)
    correction_portal = None
    node_access = None
    maintenance = None
    if config.node_reservation_access:
        node_service = NodeReservationAccessService(administration, config.node_ids)
        definitions.append(ManageNodeReservationAccessCommand(node_service))
        node_access = NodeReservationAccessPortal(login, node_service)
    if config.maintenance_administration:
        assert config.booking is not None
        calendar_service = MaintenanceCalendarService(
            sessions,
            config.namespace,
            targets,
            config.node_ids,
            config.booking.maintenance,
            clock=clock,
        )
        definitions.append(PublishMaintenanceCalendarCommand(calendar_service))
        maintenance = MaintenanceCalendarPortal(login, calendar_service)
    if config.report_correction_plans:
        correction_work = ReportCorrectionWorkService(
            ReportCorrectionSources(
                sessions,
                config.namespace,
                config.report_correction_plans,
                clock=clock,
                source_changed=report_retention_wakeup(
                    sessions, config.retention_status, config.report_correction_plans, clock
                ),
            ),
            enabled=True,
        )
        correction_publication = ReportPublicationService(correction_work)
        definitions.extend(
            (
                PrepareReportCorrectionCommand(correction_work),
                PublishReportCorrectionCommand(correction_publication),
                ReviewSharedWeekCommand(correction_work),
                SealReportSharedDayCommand(correction_work),
                CancelReportCorrectionCommand(correction_work),
            )
        )
        correction_portal = ReportCorrectionPortal(login, correction_publication)
    ceiling = GuardedAccessService(sessions, {"usage.read_all": "identity.manage"})
    history = IndexedUsageHistoryService(sessions, clock=clock)
    history.access = ceiling
    windows = UsageWindowReader(
        sessions, personal_node_projection=config.personal_node_snapshots, clock=history.clock
    )
    windows.access = ceiling
    plans = WeeklyPlanReader(sessions)
    plans.access = ceiling
    coverage_plans = (
        CoverageScheduleReader(
            sessions,
            config.coverage_plan_ids,
            clock=clock,
            include_node_for_personal=config.personal_node_snapshots,
            historical_plan_ids=config.historical_coverage_plan_ids,
        )
        if config.coverage_plan_ids
        else None
    )
    if coverage_plans is not None:
        coverage_plans.access = ceiling
    activity = None
    if config.activity_preview:
        reader = ActivityPreviewService(
            sessions,
            VegaUsageArchive(sessions),
            hardware_source=VegaGpuHardwareObservations(sessions)
            if config.activity_preview.hardware_metrics
            else None,
        )
        reader.access = ceiling
        activity = ActivityPreviewAccess(reader, config.activity_preview)
    hardware = VegaService(sessions, settings)
    functional_reads = None
    if config.workspace_overview:
        functional_reads = build_functional_reads(
            personal_combined_weekly_reports=PersonalCombinedWeeklyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None
            and config.combined_weekly_reports
            and config.personal_node_snapshots
            else None,
            combined_weekly_reports=CombinedWeeklyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None and config.combined_weekly_reports
            else None,
            node_daily_reports=NodeDailyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None
            else None,
            daily_reports=PersonalDailyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None and config.personal_node_snapshots
            else None,
            monthly_reports=PersonalMonthlyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None and config.personal_node_snapshots
            else None,
            node_weekly_reports=NodeWeeklyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None
            else None,
            weekly_reports=PersonalWeeklyQueries(
                sessions, config.namespace, config.node_ids, coverage_plans
            )
            if coverage_plans is not None and config.personal_node_snapshots
            else None,
            quota=policy.own_quota.service if policy and policy.own_quota else None,
            reminders=reminders,
            reservation_changes=config.own_reservation_changes,
            booking=config.booking is not None,
            hardware=GeneralHardwareQueries(hardware, config.namespace, config.node_ids),
            usage=PersonalUsageQueries(
                sessions, config.namespace, config.node_ids, clock=clock, portal=True
            ),
            reservations=PersonalReservationQueries(
                sessions,
                reservations,
                config.namespace,
                ReservationQueryLimits(),
                labels=targets,
            ),
        )
    subscriptions = None
    if workflows is not None and reminders is not None and functional_reads is not None:
        subscriptions = ReadSubscriptionService(
            SubscriptionSources(workflows, functional_reads, config.node_ids),
            config.reminder_user_ids,
        )
        scheduler = SchedulerService(
            sessions,
            (
                (
                    TaskDefinition(
                        kind=reminders.kind, permission=REMINDER_PERMISSION, scope_type="global"
                    ),
                    reminders,
                ),
                (
                    TaskDefinition(
                        kind=subscriptions.kind, permission=REMINDER_PERMISSION, scope_type="global"
                    ),
                    subscriptions,
                ),
            ),
            limits=SchedulerLimits(transaction_timeout_ms=5000, lease_seconds=15),
            clock=clock,
        )
        reminders.scheduler = subscriptions.scheduler = scheduler
        definitions.extend(
            (
                ReadSubscriptionCommand(subscriptions, "create"),
                ReadSubscriptionCommand(subscriptions, "stop"),
                ReadSubscriptionCommand(subscriptions, "reschedule"),
            )
        )
    commands = CommandService(
        sessions,
        definitions,
        confirmation_key=config.confirmation_key,
        confirmation_ttl_seconds=config.confirmation_ttl_seconds,
        clock=clock,
    )
    intake = CommandIntakeService(
        commands,
        config.namespace,
        config.intake_limits,
        confirmation_key_id=config.confirmation_key_id,
    )
    surface = UserCommandSurface(
        UserCommandGateway(
            intake, tuple(command.definition.name for command in definitions), config.gateway_limits
        ),
        authentication,
    )
    usage = UsageHistorySurface(
        history,
        authentication,
        config.node_ids,
        saved_windows=windows,
        gpu_labels=targets,
        session_occupancy=SessionOccupancyService(
            VegaUsageSpans(), NodeUserHistoryService(sessions)
        )
        if config.session_occupancy
        else None,
        weekly_reports=WeeklyReportReader(history),
        weekly_plans=plans,
        coverage_plans=coverage_plans,
        combined_weekly_reports=config.combined_weekly_reports,
        activity=activity,
    )
    roster = None
    if slack.configured or directory_provider is not None:
        roster = IdentityAdminSurface(
            surface,
            AccessDirectoryQueries(administration),
            directory_provider or SlackDirectoryClient(slack),
            config.node_ids,
            IdentityQueryLimits(),
            directory_command="identity.manage_members",
        )
    portal = MemberPortalSurface(
        manager,
        authentication,
        surface,
        usage,
        GeneralUsageService(sessions, clock=clock),
        hardware,
        config.node_ids,
        origin=config.origin,
        roster=roster,
        live_preview_origin=live_preview_origin,
        retention_status=RetentionStatusReader(
            sessions, config.retention_status, clock=clock, retry_enabled=config.retention_retries
        )
        if config.retention_status
        else None,
        own_reservation_changes=config.own_reservation_changes,
        booking_rules=config.booking.rules if config.booking else None,
        booking_rules_reader=availability if config.booking else None,
        report_corrections=correction_portal,
        node_access=node_access,
        maintenance=maintenance,
        reservation_administration=reservation_administration,
        reminders=ReminderPortal(login, reminders) if reminders is not None else None,
        gpu_watches=GpuWatchPortal(login, gpu_watches) if gpu_watches is not None else None,
        workflow_handoffs=workflow_handoffs,
        subscriptions=subscriptions,
        workflow_booking_handoffs=workflow_booking_handoffs,
        accounts=PasswordAccountService(
            sessions,
            login,
            config.confirmation_key,
            invitation_sender
            or (
                SlackInvitationSender(SlackClient(slack), slack.team_id)
                if slack.configured
                else None
            ),
            clock=clock,
        ),
    )
    return MemberComponents(
        reservations=reservations,
        portal=portal,
        worker=CommandWorker(intake, config.worker_limits),
        functional_reads=functional_reads,
        subscriptions=subscriptions,
        policy_workspace=policy.surface if policy is not None else None,
        own_quota=policy.own_quota if policy is not None else None,
    )
