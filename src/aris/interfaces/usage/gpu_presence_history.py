"""Current-node authorization and minimal presentation of saved GPU absence intervals."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.schemas import AccessContract
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.usage.activity_service import _current_subject
from aris.interfaces.usage.reporting_history import NodeHistoryInput
from aris.modules.lyra.sampling_history_service import SamplingHistoryService
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations

if TYPE_CHECKING:
    from aris.interfaces.usage.service import UsageHistorySurface


class GpuPresenceHistoryInput(NodeHistoryInput):
    view: Literal["gpu_presence_history"]
    before_gpu_uuid: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def exact_cursor(self) -> "GpuPresenceHistoryInput":
        if (self.before_seq is None) != (self.before_gpu_uuid is None):
            raise ValueError("Presence pagination requires the complete saved cursor")
        return self


class GpuPresenceHistoryItem(AccessContract):
    gpu_uuid: str
    index: int
    previous_present_at: AwareDatetime
    first_missing_at: AwareDatetime
    last_missing_at: AwareDatetime
    independent_missing: int
    outcome: Literal["ongoing", "recovered", "observation_gap"]
    recovered_at: AwareDatetime | None
    observation_lost_at: AwareDatetime | None


class GpuPresenceHistoryPage(AccessContract):
    node_id: str
    tracking_started: bool
    last_confirmed_at: AwareDatetime | None
    items: tuple[GpuPresenceHistoryItem, ...] = Field(max_length=32)
    next_before_seq: str | None
    next_before_gpu_uuid: str | None
    read_at: AwareDatetime


def gpu_presence_history(
    surface: "UsageHistorySurface",
    authorization: str | None,
    request_id: str,
    query: GpuPresenceHistoryInput,
) -> GpuPresenceHistoryPage:
    query = GpuPresenceHistoryInput.model_validate(query.model_dump(mode="json"))
    subject = surface.authenticator.authenticate(authorization)
    activity = surface.activity
    if activity is None:
        raise DomainError("USAGE_NOT_CONFIGURED", "GPU presence history is unavailable", 503)
    if query.node_id not in surface.node_ids or query.node_id not in activity.node_ids:
        raise DomainError("PERMISSION_DENIED", "Node is outside this history interface", 403)
    user = _current_subject(surface, subject, query.node_id)
    source = next(item for item in activity.config.sources if item.node_id == query.node_id)
    reader = SamplingHistoryService(
        activity.reader.source, VegaGpuHardwareObservations(activity.reader.sessions)
    )
    reader.access = activity.reader.access
    history = reader.presence_latest(
        ActorContext(actor_id=user, request_id=request_id),
        source,
        limit=query.limit + 1,
        before=(int(query.before_seq), query.before_gpu_uuid)
        if query.before_seq is not None and query.before_gpu_uuid is not None
        else None,
    )
    if _current_subject(surface, subject, query.node_id) != user:
        raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
    selected = history.records[: query.limit]
    more = len(history.records) > len(selected)
    return GpuPresenceHistoryPage(
        node_id=query.node_id,
        tracking_started=history.first_seq is not None,
        last_confirmed_at=history.last_confirmed_at,
        items=tuple(
            GpuPresenceHistoryItem(
                gpu_uuid=value.gpu.gpu_uuid,
                index=value.gpu.index,
                previous_present_at=value.previous_present.sampled_at,
                first_missing_at=value.first_missing.sampled_at,
                last_missing_at=value.last_missing.sampled_at,
                independent_missing=value.independent_missing,
                outcome=value.outcome,
                recovered_at=value.recovery.sampled_at if value.recovery else None,
                observation_lost_at=value.observation_lost.sampled_at
                if value.observation_lost
                else None,
            )
            for value in selected
        ),
        next_before_seq=selected[-1].first_missing.source_seq if more else None,
        next_before_gpu_uuid=selected[-1].gpu.gpu_uuid if more else None,
        read_at=datetime.now(UTC),
    )
