"""Bind role tool schemas to the existing personal query interfaces."""

from time import monotonic
from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import (
    TOOL_ROLES,
    FunctionalReadRuntime,
    ReadToolCall,
    ReadToolFact,
    ToolName,
    bind_read_tool,
)
from aris.intelligence.read_plan import ReadPlan, ReadTask, execute_read_plan
from aris.interfaces.members.general_hardware import GeneralHardwareQueries, GeneralNode
from aris.interfaces.reservations.schemas import (
    LabeledMinePage,
    LabeledReservationBookingPreview,
    LabeledReservationChangePreview,
)
from aris.interfaces.reservations.service import PersonalReservationQueries
from aris.interfaces.usage.combined_weekly import (
    CombinedWeeklyQueries,
    CombinedWeeklyQuery,
    CombinedWeeklySummary,
)
from aris.interfaces.usage.monthly_service import PersonalMonthlyQuery
from aris.interfaces.usage.node_daily import NodeDailyQueries, NodeDailySummary
from aris.interfaces.usage.node_weekly import NodeWeeklyQueries, NodeWeeklySummary
from aris.interfaces.usage.personal import PersonalUsageQueries, PersonalUsageSummary, ReportPeriod
from aris.interfaces.usage.personal_combined_weekly import (
    PersonalCombinedWeeklyQueries,
    PersonalCombinedWeeklySummary,
)
from aris.interfaces.usage.personal_daily import (
    PersonalDailyQueries,
    PersonalDailyQuery,
    PersonalDailySummary,
)
from aris.interfaces.usage.personal_monthly import PersonalMonthlyQueries, PersonalMonthlySummary
from aris.interfaces.usage.personal_weekly import (
    PersonalWeeklyQueries,
    PersonalWeeklyQuery,
    PersonalWeeklySummary,
)
from aris.modules.nova.availability_schemas import AvailabilityQuery, AvailabilityResult
from aris.modules.nova.booking_preview_schemas import PreviewReservationExtension
from aris.modules.nova.own_policy_usage import OwnPolicyUsage, OwnPolicyUsageService
from aris.modules.nova.reservation_schemas import (
    CreateReservation,
    MineQuery,
    OwnerReservationPreviewQuery,
)
from aris.modules.reminders.schemas import (
    PreviewReminderCancellation,
    PreviewReminderCreation,
    PreviewReminderReplacement,
    ReminderPage,
    ReminderPreview,
    ReminderQuery,
)
from aris.modules.reminders.service import ReminderService
from aris.modules.vega.target_schemas import GpuCatalogPage


class NodeReadInput(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class MineUsageInput(NodeReadInput):
    period: ReportPeriod = "week"


class BriefUnavailable(AccessContract):
    tool: ToolName
    reason: Literal["not_enabled", "access_denied", "unavailable", "deadline"]


class WorkspaceBrief(MineUsageInput):
    request_id: str
    sections: tuple[ReadToolFact | BriefUnavailable, ...]


class HardwareIntent(NodeReadInput):
    intent: Literal["hardware"]


class UsageIntent(MineUsageInput):
    intent: Literal["personal_usage"]


class PersonalWeeklyIntent(PersonalWeeklyQuery):
    intent: Literal["personal_weekly_report"]


class PersonalDailyIntent(PersonalDailyQuery):
    intent: Literal["personal_daily_report"]


class PersonalMonthlyIntent(PersonalMonthlyQuery):
    intent: Literal["personal_monthly_report"]


class NodeWeeklyIntent(PersonalWeeklyQuery):
    intent: Literal["node_weekly_report"]


class NodeDailyIntent(PersonalDailyQuery):
    intent: Literal["node_daily_report"]


class CombinedWeeklyIntent(CombinedWeeklyQuery):
    intent: Literal["combined_weekly_report"]


class PersonalCombinedWeeklyIntent(CombinedWeeklyQuery):
    intent: Literal["personal_combined_weekly_report"]


class ReservationsIntent(MineQuery):
    intent: Literal["personal_reservations"]


class ReservationChangeIntent(OwnerReservationPreviewQuery):
    intent: Literal["reservation_change_preview"]


class ReservationChoicesIntent(AccessContract):
    intent: Literal["reservation_choices"]


class ReservationAvailabilityIntent(AvailabilityQuery):
    intent: Literal["reservation_availability"]


class WorkspaceBriefIntent(MineUsageInput):
    intent: Literal["workspace_brief"]


FunctionalReadIntent = Annotated[
    HardwareIntent
    | UsageIntent
    | PersonalWeeklyIntent
    | PersonalDailyIntent
    | NodeWeeklyIntent
    | NodeDailyIntent
    | PersonalMonthlyIntent
    | CombinedWeeklyIntent
    | PersonalCombinedWeeklyIntent
    | ReservationsIntent
    | WorkspaceBriefIntent
    | ReservationChangeIntent
    | ReservationChoicesIntent
    | ReservationAvailabilityIntent,
    Field(discriminator="intent"),
]
_INTENT: TypeAdapter[FunctionalReadIntent] = TypeAdapter(FunctionalReadIntent)


def dispatch_functional_read(
    runtime: FunctionalReadRuntime,
    actor: ExternalCommandActor,
    payload: dict[str, JsonValue],
) -> ReadToolFact | WorkspaceBrief:
    """Route a structured read request with identity supplied by the trusted gateway."""
    try:
        request = _INTENT.validate_python(payload)
    except ValidationError:
        raise DomainError("FUNCTIONAL_INPUT_INVALID", "Read intent is invalid", 422) from None
    if isinstance(request, WorkspaceBriefIntent):
        query = MineUsageInput(node_id=request.node_id, period=request.period)
        return read_workspace_brief(runtime, actor, query)
    tool: ToolName
    if isinstance(request, HardwareIntent):
        tool = "vega.hardware.general"
    elif isinstance(request, UsageIntent):
        tool = "lyra.usage.mine"
    elif isinstance(request, PersonalWeeklyIntent):
        tool = "lyra.reports.weekly.mine"
    elif isinstance(request, PersonalDailyIntent):
        tool = "lyra.reports.daily.mine"
    elif isinstance(request, PersonalMonthlyIntent):
        tool = "lyra.reports.monthly.mine"
    elif isinstance(request, NodeWeeklyIntent):
        tool = "lyra.reports.weekly.node"
    elif isinstance(request, NodeDailyIntent):
        tool = "lyra.reports.daily.node"
    elif isinstance(request, CombinedWeeklyIntent):
        tool = "lyra.reports.weekly.combined.node"
    elif isinstance(request, PersonalCombinedWeeklyIntent):
        tool = "lyra.reports.weekly.combined.mine"
    elif isinstance(request, ReservationsIntent):
        tool = "nova.reservations.mine"
    elif isinstance(request, ReservationChoicesIntent):
        tool = "nova.reservations.choices"
    elif isinstance(request, ReservationAvailabilityIntent):
        tool = "nova.reservations.availability"
    else:
        tool = "nova.reservations.change_preview"
    session = runtime.open_session(TOOL_ROLES[tool], actor, max_calls=1)
    return session.invoke(
        ReadToolCall(name=tool, arguments=request.model_dump(mode="json", exclude={"intent"}))
    )


def read_workspace_brief(
    runtime: FunctionalReadRuntime,
    actor: ExternalCommandActor,
    query: MineUsageInput,
) -> WorkspaceBrief:
    """Read node facts and the actor's reservation page under their original scopes."""
    actor = ExternalCommandActor.model_validate(actor.model_dump())
    query = MineUsageInput.model_validate(query.model_dump())
    plan: tuple[tuple[ToolName, dict[str, JsonValue]], ...] = (
        ("vega.hardware.general", {"node_id": query.node_id}),
        ("lyra.usage.mine", query.model_dump(mode="json")),
        ("nova.reservations.mine", {"limit": 10}),
    )
    result = execute_read_plan(
        runtime,
        actor,
        ReadPlan(
            tasks=tuple(
                ReadTask(
                    task_id=TOOL_ROLES[tool],
                    role_id=TOOL_ROLES[tool],
                    call=ReadToolCall(name=tool, arguments=arguments),
                )
                for tool, arguments in plan
            ),
            max_calls=3,
        ),
        clock=monotonic,
    )
    sections: list[ReadToolFact | BriefUnavailable] = []
    for task in result.tasks:
        if task.fact is not None:
            sections.append(task.fact)
        else:
            reason: Literal["not_enabled", "access_denied", "unavailable", "deadline"]
            match task.state:
                case "not_enabled" | "access_denied" | "deadline":
                    reason = task.state
                case _:
                    reason = "unavailable"
            sections.append(BriefUnavailable(tool=task.tool, reason=reason))
    return WorkspaceBrief(
        request_id=actor.request_id,
        node_id=query.node_id,
        period=query.period,
        sections=tuple(sections),
    )


def build_functional_reads(
    *,
    usage: PersonalUsageQueries | None = None,
    reservations: PersonalReservationQueries | None = None,
    hardware: GeneralHardwareQueries | None = None,
    reservation_changes: bool = False,
    booking: bool = False,
    reminders: ReminderService | None = None,
    quota: OwnPolicyUsageService | None = None,
    weekly_reports: PersonalWeeklyQueries | None = None,
    daily_reports: PersonalDailyQueries | None = None,
    monthly_reports: PersonalMonthlyQueries | None = None,
    node_weekly_reports: NodeWeeklyQueries | None = None,
    node_daily_reports: NodeDailyQueries | None = None,
    combined_weekly_reports: CombinedWeeklyQueries | None = None,
    personal_combined_weekly_reports: PersonalCombinedWeeklyQueries | None = None,
) -> FunctionalReadRuntime:
    if (reservation_changes or booking) and reservations is None:
        raise ValueError("Reservation proposals require the original personal query service")
    bindings = [
        (service.namespace, service.sessions.kw.get("bind"))
        for service in (
            usage,
            reservations,
            hardware,
            reminders,
            quota,
            weekly_reports,
            daily_reports,
            monthly_reports,
            node_weekly_reports,
            node_daily_reports,
            combined_weekly_reports,
            personal_combined_weekly_reports,
        )
        if service is not None
    ]
    if bindings and any(
        namespace != bindings[0][0] or engine is not bindings[0][1]
        for namespace, engine in bindings[1:]
    ):
        raise ValueError("Functional tools require one configured identity namespace and database")
    tools = []
    if personal_combined_weekly_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.weekly.combined.mine",
                CombinedWeeklyQuery,
                PersonalCombinedWeeklySummary,
                personal_combined_weekly_reports.mine,
            )
        )
    if combined_weekly_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.weekly.combined.node",
                CombinedWeeklyQuery,
                CombinedWeeklySummary,
                combined_weekly_reports.read,
            )
        )
    if daily_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.daily.mine",
                PersonalDailyQuery,
                PersonalDailySummary,
                daily_reports.mine,
            )
        )
    if monthly_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.monthly.mine",
                PersonalMonthlyQuery,
                PersonalMonthlySummary,
                monthly_reports.mine,
            )
        )
    if node_daily_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.daily.node",
                PersonalDailyQuery,
                NodeDailySummary,
                node_daily_reports.read,
            )
        )
    if node_weekly_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.weekly.node",
                PersonalWeeklyQuery,
                NodeWeeklySummary,
                node_weekly_reports.read,
            )
        )
    if weekly_reports is not None:
        tools.append(
            bind_read_tool(
                "lyra.reports.weekly.mine",
                PersonalWeeklyQuery,
                PersonalWeeklySummary,
                weekly_reports.mine,
            )
        )
    if quota is not None:

        def own_quota(actor: ExternalCommandActor, query: NodeReadInput) -> OwnPolicyUsage:
            return quota.read_external(actor, query.node_id)

        tools.append(bind_read_tool("nova.quota.mine", NodeReadInput, OwnPolicyUsage, own_quota))
    if usage is not None:

        def mine(actor: ExternalCommandActor, query: MineUsageInput) -> PersonalUsageSummary:
            return usage.mine(actor, query.node_id, query.period)

        tools.append(bind_read_tool("lyra.usage.mine", MineUsageInput, PersonalUsageSummary, mine))
    if reservations is not None:
        tools.append(
            bind_read_tool(
                "nova.reservations.mine", MineQuery, LabeledMinePage, reservations.mine_labeled
            )
        )
        if reservation_changes:
            tools.append(
                bind_read_tool(
                    "nova.reservations.change_preview",
                    OwnerReservationPreviewQuery,
                    LabeledReservationChangePreview,
                    reservations.preview_owner_change,
                )
            )
        if booking:

            def choices(actor: ExternalCommandActor, query: AccessContract) -> GpuCatalogPage:
                return reservations.create_choices(actor)

            tools.extend(
                (
                    bind_read_tool(
                        "nova.reservations.choices", AccessContract, GpuCatalogPage, choices
                    ),
                    bind_read_tool(
                        "nova.reservations.create_preview",
                        CreateReservation,
                        LabeledReservationBookingPreview,
                        reservations.preview_creation,
                    ),
                    bind_read_tool(
                        "nova.reservations.extend_preview",
                        PreviewReservationExtension,
                        LabeledReservationBookingPreview,
                        reservations.preview_extension,
                    ),
                    bind_read_tool(
                        "nova.reservations.availability",
                        AvailabilityQuery,
                        AvailabilityResult,
                        reservations.availability,
                    ),
                )
            )
    if hardware is not None:

        def read_node(actor: ExternalCommandActor, query: NodeReadInput) -> GeneralNode:
            return hardware.read(actor, query.node_id)

        tools.append(bind_read_tool("vega.hardware.general", NodeReadInput, GeneralNode, read_node))
    if reminders is not None:

        def mine_reminders(actor: ExternalCommandActor, query: ReminderQuery) -> ReminderPage:
            return reminders.read(actor.subject, query)

        tools.extend(
            (
                bind_read_tool("nova.reminders.mine", ReminderQuery, ReminderPage, mine_reminders),
                bind_read_tool(
                    "nova.reminders.create_preview",
                    PreviewReminderCreation,
                    ReminderPreview,
                    reminders.preview_creation,
                ),
                bind_read_tool(
                    "nova.reminders.cancel_preview",
                    PreviewReminderCancellation,
                    ReminderPreview,
                    reminders.preview_cancellation,
                ),
                bind_read_tool(
                    "nova.reminders.replace_preview",
                    PreviewReminderReplacement,
                    ReminderPreview,
                    reminders.preview_replacement,
                ),
            )
        )
    return FunctionalReadRuntime(tuple(tools))
