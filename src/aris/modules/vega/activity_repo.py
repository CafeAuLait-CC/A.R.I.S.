"""Read one committed node/GPU/resource snapshot in a single SQL statement."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.modules.vega.models import GpuDevice, Node, NodeResource


@dataclass(frozen=True)
class StoredActivity:
    node: Node
    resource: NodeResource | None
    gpus: tuple[GpuDevice, ...]


class NodeActivityRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def snapshot(self, node_id: str) -> StoredActivity | None:
        rows = self.session.execute(
            select(Node, NodeResource, GpuDevice)
            .outerjoin(NodeResource, NodeResource.node_id == Node.id)
            .outerjoin(GpuDevice, GpuDevice.node_id == Node.id)
            .where(Node.id == node_id)
            .order_by(GpuDevice.index, GpuDevice.gpu_uuid)
            .limit(65)
        ).all()
        if not rows:
            return None
        if len(rows) > 64:
            raise ValueError("Node activity exceeds its GPU budget")
        return StoredActivity(rows[0][0], rows[0][1], tuple(row[2] for row in rows if row[2]))
