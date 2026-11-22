"""Bind role tool schemas to the existing personal query interfaces."""

from pydantic import Field

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.interfaces.reservations.schemas import LabeledMinePage
from aris.interfaces.reservations.service import PersonalReservationQueries
from aris.interfaces.usage.personal import PersonalUsageQueries, PersonalUsageSummary, ReportPeriod
from aris.modules.nova.reservation_schemas import MineQuery


class MineUsageInput(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    period: ReportPeriod = "week"


def build_functional_reads(
    *,
    usage: PersonalUsageQueries | None = None,
    reservations: PersonalReservationQueries | None = None,
) -> FunctionalReadRuntime:
    if (
        usage is not None
        and reservations is not None
        and (
            usage.namespace != reservations.namespace
            or usage.sessions.kw.get("bind") is not reservations.sessions.kw.get("bind")
        )
    ):
        raise ValueError("Functional tools require one configured identity namespace and database")
    tools = []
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
    return FunctionalReadRuntime(tuple(tools))
