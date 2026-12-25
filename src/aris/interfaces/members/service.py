"""The member portal composes public identity, usage and hardware services."""

from typing import TYPE_CHECKING, Annotated, Literal

if TYPE_CHECKING:
    from aris.interfaces.members.live import ControlPreview
from uuid import UUID

from pydantic import Field

from aris.core.access.directory import AccessDirectoryQueries
from aris.core.access.directory_schemas import DirectoryPage, DirectoryQuery
from aris.core.access.member_schemas import MemberAccessSummary, PortalIdentity
from aris.core.access.members import MemberAdministrationService
from aris.core.access.passwords import PasswordAccountService
from aris.core.access.schemas import AccessContract, AccessRequest, AccessScope
from aris.core.access.sessions import LoginSessionService, SessionBearerAuthenticator
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.commands.service import UserCommandSurface
from aris.interfaces.identity.service import IdentityAdminSurface, IdentityRosterPage
from aris.interfaces.identity.slack_directory import SlackRosterQuery
from aris.interfaces.members.general_hardware import (
    GeneralHardwareQueries,
    GeneralNode,
    general_node,
)
from aris.interfaces.members.gpu_watches import GpuWatchPortal
from aris.interfaces.members.maintenance import MaintenanceCalendarPortal
from aris.interfaces.members.node_access import NodeReservationAccessPortal
from aris.interfaces.members.reminders import ReminderPortal
from aris.interfaces.members.report_corrections import ReportCorrectionPortal
from aris.interfaces.members.reservation_admin import AdministrativeReservationPortal
from aris.interfaces.members.retention_status import RetentionStatusReader, RetentionStatusView
from aris.interfaces.usage.service import CalendarWindow, UsageHistorySurface, UTCWindow
from aris.modules.lyra.general_usage import GeneralUsageService, GeneralUsageTotal
from aris.modules.lyra.usage_history import UsageHistoryQuery, calendar_boundaries
from aris.modules.nova.availability import ReservationRulesReader
from aris.modules.nova.availability_schemas import BasicReservationRules
from aris.modules.nova.gpu_activity import ActivityQuery, GpuActivity, gpu_activity
from aris.modules.nova.reservation_calendar import (
    ReservationWeek,
    ReservationWeekQuery,
    read_reservation_week,
)
from aris.modules.vega.service import VegaService
from aris.modules.vega.target_service import VegaTargetService
from aris.plugins.booking_handoffs import WorkflowBookingHandoffs
from aris.plugins.reminder_handoffs import WorkflowReminderHandoffs
from aris.plugins.subscription_service import ReadSubscriptionService


class MemberDirectory(AccessContract):
    directory: DirectoryPage
    access: tuple[MemberAccessSummary, ...]


class MemberRoster(AccessContract):
    roster: IdentityRosterPage
    access: tuple[MemberAccessSummary, ...]


class PortalNodeQuery(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class GeneralQuery(PortalNodeQuery):
    window: Annotated[CalendarWindow | UTCWindow, Field(discriminator="kind")]
    include_days: bool = Field(default=False, strict=True)
    include_retention: bool = Field(default=False, strict=True)


class GeneralOverview(AccessContract):
    hardware: GeneralNode
    recorded_usage: GeneralUsageTotal
    retention: RetentionStatusView | None = None


class MemberBookingAccess(AccessContract):
    create_nodes: tuple[str, ...]
    extend_nodes: tuple[str, ...]
    max_duration_seconds: int
    min_notice_seconds: int
    max_advance_seconds: int
    max_concurrent_gpus: int | None = None


class MemberPortalSurface:
    def __init__(
        self,
        members: MemberAdministrationService,
        authenticator: SessionBearerAuthenticator,
        commands: UserCommandSurface,
        usage: UsageHistorySurface,
        general_usage: GeneralUsageService,
        hardware: VegaService,
        node_ids: tuple[str, ...],
        *,
        origin: str,
        accounts: PasswordAccountService,
        roster: IdentityAdminSurface | None = None,
        live_preview_origin: "str | ControlPreview | None" = None,
        retention_status: RetentionStatusReader | None = None,
        own_reservation_changes: bool = False,
        booking_rules: BasicReservationRules | None = None,
        booking_rules_reader: ReservationRulesReader | None = None,
        report_corrections: ReportCorrectionPortal | None = None,
        node_access: NodeReservationAccessPortal | None = None,
        maintenance: MaintenanceCalendarPortal | None = None,
        reservation_administration: AdministrativeReservationPortal | None = None,
        reminders: ReminderPortal | None = None,
        subscriptions: ReadSubscriptionService | None = None,
        gpu_watches: GpuWatchPortal | None = None,
        workflow_handoffs: WorkflowReminderHandoffs | None = None,
        workflow_booking_handoffs: WorkflowBookingHandoffs | None = None,
    ) -> None:
        self.members, self.authenticator, self.commands = members, authenticator, commands
        self.accounts = accounts
        self.login: LoginSessionService = authenticator.service
        self.directory = AccessDirectoryQueries(members.administration)
        self.usage, self.general_usage, self.hardware = usage, general_usage, hardware
        self.node_ids, self.origin, self.roster_source = node_ids, origin, roster
        self.live_preview_origin = live_preview_origin
        self.retention_status = retention_status
        self.gpu_watches = gpu_watches
        self.own_reservation_changes = own_reservation_changes
        self.booking_rules = booking_rules
        self.booking_rules_reader = booking_rules_reader
        if report_corrections is not None and report_corrections.login is not self.login:
            raise ValueError("Report correction login must match the member portal")
        self.report_corrections = report_corrections
        if node_access is not None and node_access.login is not self.login:
            raise ValueError("Node access login must match the member portal")
        self.node_access = node_access
        if maintenance is not None and maintenance.login is not self.login:
            raise ValueError("Maintenance login must match the member portal")
        self.maintenance = maintenance
        if (
            reservation_administration is not None
            and reservation_administration.login is not self.login
        ):
            raise ValueError("Reservation administration login must match the member portal")
        self.reservation_administration = reservation_administration
        if reminders is not None and reminders.login is not self.login:
            raise ValueError("Reminder login differs from the portal")
        self.reminders = reminders
        self.subscriptions = subscriptions
        self.workflow_handoffs = workflow_handoffs
        self.workflow_booking_handoffs = workflow_booking_handoffs

    def booking_access(self, user_id: UUID) -> MemberBookingAccess | None:
        """Current UI hints, with no grant and no promise a requested window is available."""
        if self.booking_rules is None:
            return None
        create: list[str] = []
        extend: list[str] = []
        access = self.members.access
        with access.sessions() as session:
            transaction_budget(session, 100, 1000, 3000)
            rules = (
                self.booking_rules_reader.rules_in_transaction(session, actor_id=user_id)
                if self.booking_rules_reader
                else self.booking_rules
            )
            if rules is None:
                return None

            def allowed(permission: str, scope: AccessScope) -> bool:
                try:
                    access.require_in_transaction(
                        session, AccessRequest(user_id=user_id, permission=permission, scope=scope)
                    )
                except DomainError as error:
                    if error.code != "PERMISSION_DENIED":
                        raise
                    return False
                return True

            can_extend = allowed("reservation.extend_own", AccessScope(type="global", id="*"))
            for node in self.node_ids:
                scope = AccessScope(type="node", id=node)
                if allowed("reservation.create", scope):
                    create.append(node)
                if can_extend and allowed("reservation.extend", scope):
                    extend.append(node)
        return MemberBookingAccess(
            create_nodes=tuple(create),
            extend_nodes=tuple(extend),
            **rules.model_dump(),
        )

    def reservation_actions(
        self, user_id: UUID
    ) -> tuple[Literal["cancel", "release", "shorten"], ...]:
        """UI hints only; Nova checks owner, version and grants again when writing."""
        if not self.own_reservation_changes:
            return ()
        actions: list[Literal["cancel", "release", "shorten"]] = []
        access = self.members.access
        with access.sessions() as session:
            transaction_budget(session, 100, 1000, 3000)
            for action, permission in (
                ("cancel", "reservation.cancel_own"),
                ("release", "reservation.release_own"),
            ):
                try:
                    access.require_in_transaction(
                        session,
                        AccessRequest(
                            user_id=user_id,
                            permission=permission,
                            scope=AccessScope(type="global", id="*"),
                        ),
                    )
                except DomainError as error:
                    if error.code != "PERMISSION_DENIED":
                        raise
                else:
                    if action == "cancel":
                        actions.append("cancel")
                    else:
                        actions.append("release")
        if "cancel" in actions and "release" in actions:
            actions.append("shorten")
        return tuple(actions)

    def can_read_reservations(self, user_id: UUID) -> bool:
        """A navigation hint; the actual personal query checks current authority again."""
        access = self.members.access
        with access.sessions() as session:
            transaction_budget(session, 100, 1000, 3000)
            try:
                access.require_in_transaction(
                    session,
                    AccessRequest(
                        user_id=user_id,
                        permission="reservation.mine",
                        scope=AccessScope(type="global", id="*"),
                    ),
                )
            except DomainError as error:
                if error.code == "PERMISSION_DENIED":
                    return False
                raise
        return True

    def identity(self, authorization: str | None) -> PortalIdentity:
        return self.members.identity(self.authenticator.authenticate(authorization))

    def authorize_preview(self, token: str, csrf: str, node_ids: tuple[str, ...]) -> UUID:
        actor = self.login.current(token, csrf).principal.user_id
        if not set(node_ids).issubset(self.node_ids):
            raise DomainError("PERMISSION_DENIED", "Node is outside this portal", 403)
        access = self.members.access
        with access.sessions() as session, session.no_autoflush:
            transaction_budget(session, 100, 1000, 3000)
            for node in node_ids:
                access.require_in_transaction(
                    session,
                    AccessRequest(
                        user_id=actor,
                        permission="usage.read_general",
                        scope=AccessScope(type="node", id=node),
                    ),
                )
        return UUID(str(actor))

    def read_directory(
        self, authorization: str | None, after: str | None, limit: int
    ) -> MemberDirectory:
        actor = self.identity(authorization)
        page = self.directory.page(
            actor.user_id, DirectoryQuery(node_ids=self.node_ids, after=after, limit=limit)
        )
        summary = self.members.summaries(
            actor.user_id, tuple(member.user_id for member in page.members)
        )
        if self.identity(authorization).user_id != actor.user_id:
            raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
        return MemberDirectory(directory=page, access=summary)

    def roster(
        self, authorization: str | None, request_id: str, query: SlackRosterQuery
    ) -> MemberRoster:
        if self.roster_source is None:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Slack member loading is not configured", 503
            )
        actor = self.identity(authorization)
        page = self.roster_source.roster(authorization, request_id, query)
        summary = self.members.summaries(
            actor.user_id,
            tuple(member.registered.user_id for member in page.members if member.registered),
        )
        if self.identity(authorization).user_id != actor.user_id:
            raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
        return MemberRoster(roster=page, access=summary)

    def activity(self, token: str, request_id: str, selection: ActivityQuery) -> GpuActivity:
        current = self.login.current(token)
        reader = self.usage.coverage_plans
        if reader is None:
            raise DomainError("NOT_FOUND", "Daily GPU activity unavailable", 404)
        actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
        result = gpu_activity(reader, self.general_usage, actor, self.node_ids, selection)
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "Session changed", 403)
        return result

    def current_hardware(self, token: str, request_id: str, node_id: str) -> GeneralNode:
        current = self.login.current(token)
        reader = GeneralHardwareQueries(
            self.hardware, self.members.administration.namespace, self.node_ids
        )
        hardware = reader.read(
            ExternalCommandActor(subject=current.subject, request_id=request_id), node_id
        )
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != current.principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Session changed", 403)
        return hardware

    def reservation_week(self, token: str, query: ReservationWeekQuery) -> ReservationWeek:
        if query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node is outside this portal", 403)
        current = self.login.current(token)
        actor = current.principal
        access = self.members.access
        own = AccessRequest(
            user_id=actor.user_id,
            permission="reservation.mine",
            scope=AccessScope(type="global", id="*"),
        )
        scoped = AccessRequest(
            user_id=actor.user_id,
            permission="reservation.create",
            scope=AccessScope(type="node", id=query.node_id),
        )
        hardware = AccessRequest(
            user_id=actor.user_id, permission="usage.read_general", scope=scoped.scope
        )
        with access.sessions() as db:
            transaction_budget(db, 100, 1000, 5000)
            access.require_in_transaction(db, own)
            granted = []
            for request in (hardware, scoped):
                try:
                    access.require_in_transaction(db, request)
                except DomainError as error:
                    if error.code != "PERMISSION_DENIED":
                        raise
                else:
                    granted.append(request)
            result = read_reservation_week(
                db,
                VegaTargetService(self.hardware.sessions, self.hardware.settings),
                query,
                actor.user_id,
                timezone=actor.timezone,
                include_others=hardware in granted and scoped in granted,
                include_inventory=hardware in granted,
            )
            access.require_in_transaction(db, own)
            for request in granted:
                access.require_in_transaction(db, request)
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.user_id:
            raise DomainError("PERMISSION_DENIED", "Session changed", 403)
        return result

    def _require_general_access(self, user_id: UUID, node_id: str, *, retention: bool) -> None:
        access = self.members.access
        if retention:
            access.require_permission(
                AccessRequest(
                    user_id=user_id,
                    permission="identity.manage",
                    scope=AccessScope(type="global", id="*"),
                )
            )
        access.require_permission(
            AccessRequest(
                user_id=user_id,
                permission="usage.read_general",
                scope=AccessScope(type="node", id=node_id),
            )
        )

    def read_retention(self, authorization: str | None, node_id: str) -> RetentionStatusView:
        if node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node is outside this portal", 403)
        actor = self.identity(authorization)
        self._require_general_access(actor.user_id, node_id, retention=True)
        status = self.retention_status.read(node_id) if self.retention_status else None
        if self.identity(authorization).user_id != actor.user_id:
            raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
        self._require_general_access(actor.user_id, node_id, retention=True)
        if status is None:
            raise DomainError("NOT_FOUND", "Retention is not configured for this node", 404)
        return status

    def general(
        self, authorization: str | None, request_id: str, query: GeneralQuery
    ) -> GeneralOverview:
        if query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node is outside this portal", 403)
        actor = self.identity(authorization)
        self._require_general_access(
            actor.user_id, query.node_id, retention=query.include_retention
        )
        if isinstance(query.window, CalendarWindow):
            bounds = calendar_boundaries(
                query.window.start_date, query.window.end_date, query.window.timezone
            )
            start, end = bounds[0], min(bounds[-1], self.general_usage._now())
        else:
            start, end = query.window.start_at, query.window.end_at
        try:
            window = UsageHistoryQuery(
                node_id=query.node_id, start_at=start, end_at=end, timezone=query.window.timezone
            )
        except ValueError:
            raise DomainError("VALIDATION_ERROR", "Select a valid past usage window", 422) from None
        total = self.general_usage.total(
            ActorContext(actor_id=actor.user_id, request_id=request_id),
            window,
            include_days=query.include_days,
        )
        current = general_node(self.hardware.resource_status(), query.node_id)
        retention = (
            self.retention_status.read(query.node_id)
            if query.include_retention and self.retention_status is not None
            else None
        )
        self._require_general_access(
            actor.user_id, query.node_id, retention=query.include_retention
        )
        if self.identity(authorization).user_id != UUID(str(actor.user_id)):
            raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
        return GeneralOverview(hardware=current, recorded_usage=total, retention=retention)
