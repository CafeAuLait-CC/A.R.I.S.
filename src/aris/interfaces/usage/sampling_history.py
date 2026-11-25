"""Present durable collection faults without raw packets or user usage details."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime

from aris.core.access.schemas import AccessContract
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.usage.activity_service import _current_subject
from aris.interfaces.usage.reporting_history import NodeHistoryInput
from aris.modules.lyra.sampling_history_service import SamplingHistoryService
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations

if TYPE_CHECKING:
    from aris.interfaces.usage.service import UsageHistorySurface


class SamplingHistoryInput(NodeHistoryInput):
    view: Literal["gpu_sampling_history"]


class SamplingHistoryItem(AccessContract):
    first_seq: str
    first_error_at: AwareDatetime
    last_error_at: AwareDatetime
    independent_errors: int
    outcome: Literal["ongoing", "recovered", "observation_gap"]
    recovered_at: AwareDatetime | None


class SamplingHistoryPage(AccessContract):
    node_id: str
    items: tuple[SamplingHistoryItem, ...]
    next_before_seq: str | None
    read_at: AwareDatetime


def sampling_history(
    surface: "UsageHistorySurface",
    authorization: str | None,
    request_id: str,
    query: SamplingHistoryInput,
) -> SamplingHistoryPage:
    query = SamplingHistoryInput.model_validate(query.model_dump(mode="json"))
    subject = surface.authenticator.authenticate(authorization)
    activity = surface.activity
    if activity is None:
        raise DomainError("USAGE_NOT_CONFIGURED", "GPU sampling history is unavailable", 503)
    if query.node_id not in surface.node_ids or query.node_id not in activity.node_ids:
        raise DomainError("PERMISSION_DENIED", "Node is outside this history interface", 403)
    user = _current_subject(surface, subject, query.node_id)
    source = next(item for item in activity.config.sources if item.node_id == query.node_id)
    reader = SamplingHistoryService(
        activity.reader.source, VegaGpuHardwareObservations(activity.reader.sessions)
    )
    reader.access = activity.reader.access
    records = reader.latest(
        ActorContext(actor_id=user, request_id=request_id),
        source,
        limit=query.limit + 1,
        before_seq=int(query.before_seq) if query.before_seq is not None else None,
    )
    selected = records[: query.limit]
    if _current_subject(surface, subject, query.node_id) != user:
        raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
    return SamplingHistoryPage(
        node_id=query.node_id,
        items=tuple(
            SamplingHistoryItem(
                first_seq=value.first_error.source_seq,
                first_error_at=value.first_error.sampled_at,
                last_error_at=value.last_error.sampled_at,
                independent_errors=value.independent_errors,
                outcome=value.outcome,
                recovered_at=value.recovery.sampled_at if value.recovery else None,
            )
            for value in selected
        ),
        next_before_seq=selected[-1].first_error.source_seq if len(records) > query.limit else None,
        read_at=datetime.now(UTC),
    )
