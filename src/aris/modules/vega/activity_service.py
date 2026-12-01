"""Vega owns classification of its committed current activity observation."""

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from aris.core.config import Settings
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.vega.activity_repo import NodeActivityRepository
from aris.modules.vega.activity_schemas import ActivityGpu, NodeActivityFact, NodeActivityQuery
from aris.modules.vega.gpu_activity import gpu_activity
from aris.modules.vega.resource_schemas import ResourceObservation


class VegaNodeActivity:
    def __init__(
        self, settings: Settings, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.settings, self.clock = settings, clock

    def read_in_transaction(self, db: Session, query: NodeActivityQuery) -> NodeActivityFact:
        now = utc(self.clock())
        try:
            with db.no_autoflush:
                stored = NodeActivityRepository(db).snapshot(query.node_id)
            if stored is None:
                return NodeActivityFact(
                    node_id=query.node_id,
                    generated_at=now,
                    observed_at=None,
                    sample_seq=0,
                    current=False,
                    stale_after_seconds=self.settings.stale_after_seconds,
                )
            node = stored.node
            observed = utc(node.telemetry_at) if node.telemetry_at else None
            current = (
                observed is not None
                and 0 <= (now - observed).total_seconds() < self.settings.stale_after_seconds
                and 0
                <= (now - utc(node.observed_at)).total_seconds()
                < self.settings.stale_after_seconds
                and not (
                    node.collector_status == "error"
                    and node.collector_health_at is not None
                    and utc(node.collector_health_at) >= observed
                )
            )
            compute = (
                ResourceObservation.model_validate(stored.resource.observation).compute
                if stored.resource is not None
                else None
            )
            processes = (
                {part.gpu_uuid: part.reported_processes for part in compute.gpus}
                if compute is not None
                and compute.quality == "ok"
                and 0
                <= (now - compute.observed_at).total_seconds()
                < self.settings.stale_after_seconds
                else {}
            )
            return NodeActivityFact(
                node_id=query.node_id,
                agent_id=node.agent_id,
                generated_at=now,
                observed_at=observed,
                sample_seq=node.telemetry_seq,
                current=current,
                stale_after_seconds=self.settings.stale_after_seconds,
                gpus=tuple(
                    ActivityGpu(
                        gpu_uuid=gpu.gpu_uuid,
                        index=gpu.index,
                        model=gpu.model,
                        state=gpu_activity(
                            gpu.memory_used_mib,
                            gpu.utilization_percent,
                            processes.get(gpu.gpu_uuid),
                        )
                        if current and gpu.present
                        else "unknown",
                    )
                    for gpu in stored.gpus
                ),
            )
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current GPU activity is unavailable", 503
            ) from None
