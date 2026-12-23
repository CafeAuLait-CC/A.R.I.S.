"""Bounded reads of the current GPU and its contiguous source suffix."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import String, case, cast, func, select
from sqlalchemy.orm import Session

from aris.modules.vega.models import AgentMessage, GpuDevice, Node, NodeResource
from aris.modules.vega.repo import StoredUsageMessage
from aris.modules.vega.usage_archive_schemas import (
    MAX_ARCHIVE_MESSAGES,
    MAX_ARCHIVE_SOURCE_CHARACTERS,
)


@dataclass(frozen=True)
class IdleHead:
    agent_id: str
    last_seq: int
    observed_at: datetime
    received_at: datetime
    telemetry_seq: int
    telemetry_at: datetime
    telemetry_received_at: datetime
    memory_used_mib: int
    utilization_percent: int
    observation: dict[str, Any]


class IdleEvidenceRepository:
    def __init__(self, session: Session):
        self.session = session

    def head(self, node_id: str, gpu_uuid: str, *, lock: bool) -> IdleHead | None:
        # Read scalar columns instead of possibly stale ORM identities. At release,
        # synchronize with VegaRepository.lock_node until the caller commits.
        query = (
            select(
                Node.agent_id,
                Node.last_seq,
                Node.observed_at,
                Node.received_at,
                Node.telemetry_seq,
                Node.telemetry_at,
                Node.telemetry_received_at,
                GpuDevice.memory_used_mib,
                GpuDevice.utilization_percent,
                NodeResource.observation,
            )
            .select_from(Node)
            .join(NodeResource, NodeResource.node_id == Node.id)
            .join(GpuDevice, GpuDevice.node_id == Node.id)
            .where(
                Node.id == node_id,
                GpuDevice.gpu_uuid == gpu_uuid,
                GpuDevice.present,
                Node.collector_status == "ok",
                Node.telemetry_at.is_not(None),
                Node.telemetry_received_at.is_not(None),
                NodeResource.seq == Node.telemetry_seq,
                NodeResource.last_seq == Node.telemetry_seq,
            )
        )
        if lock:
            query = query.with_for_update(read=True, of=Node)
        row = self.session.execute(query).one_or_none()
        return IdleHead(*row) if row else None

    def suffix(self, head: IdleHead, since: datetime) -> Iterator[StoredUsageMessage]:
        # Always use the indexed agent/sequence key. Filtering a late replay,
        # stale sample or missing row creates a sequence hole and stops the scan.
        m = AgentMessage
        total = func.sum(func.length(cast(m.payload, String))).over()
        cursor = head.last_seq
        floor = max(0, cursor - 4096)
        while cursor > floor:
            low = max(floor, cursor - MAX_ARCHIVE_MESSAGES)
            rows = self.session.execute(
                select(
                    m.agent_id,
                    m.node_id,
                    m.message_id,
                    m.seq,
                    m.message_kind,
                    m.observed_at,
                    m.received_at,
                    m.fingerprint,
                    case((total <= MAX_ARCHIVE_SOURCE_CHARACTERS, m.payload)),
                )
                .where(
                    m.agent_id == head.agent_id,
                    m.seq > low,
                    m.seq <= cursor,
                    m.applied_to_current,
                    m.observed_at >= since,
                )
                .order_by(m.seq.desc())
            ).all()
            for row in rows:
                if row.seq != cursor or row[-1] is None:
                    return
                yield StoredUsageMessage(*row)
                cursor -= 1
            if cursor != low:
                return
