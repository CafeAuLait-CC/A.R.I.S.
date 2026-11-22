"""Bind role tool schemas to the existing personal query interfaces."""

from pydantic import Field

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.interfaces.members.general_hardware import GeneralHardwareQueries, GeneralNode
from aris.interfaces.reservations.schemas import LabeledMinePage
from aris.interfaces.reservations.service import PersonalReservationQueries
from aris.interfaces.usage.personal import PersonalUsageQueries, PersonalUsageSummary, ReportPeriod
from aris.modules.nova.reservation_schemas import MineQuery


class NodeReadInput(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class MineUsageInput(NodeReadInput):
    period: ReportPeriod = "week"


def build_functional_reads(
    *,
    usage: PersonalUsageQueries | None = None,
    reservations: PersonalReservationQueries | None = None,
    hardware: GeneralHardwareQueries | None = None,
) -> FunctionalReadRuntime:
    bindings = [
        (service.namespace, service.sessions.kw.get("bind"))
        for service in (usage, reservations, hardware)
        if service is not None
    ]
    if bindings and any(
        namespace != bindings[0][0] or engine is not bindings[0][1]
        for namespace, engine in bindings[1:]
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
    if hardware is not None:

        def read_node(actor: ExternalCommandActor, query: NodeReadInput) -> GeneralNode:
            return hardware.read(actor, query.node_id)

        tools.append(bind_read_tool("vega.hardware.general", NodeReadInput, GeneralNode, read_node))
    return FunctionalReadRuntime(tuple(tools))
