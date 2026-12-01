import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from aris.modules.gpu_watches.models import GpuWatchRow
from aris.modules.gpu_watches.schemas import GpuWatchQuery


class GpuWatchRepository:
    def __init__(self, db: Session, namespace: str) -> None:
        self.db, self.namespace = db, namespace

    def lock_capacity(self) -> None:
        if self.db.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(("aris.gpu-watches/" + self.namespace).encode()).digest()[:8],
                "big",
                signed=True,
            )
            self.db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def get(self, identifier: UUID, *, lock: bool = False) -> GpuWatchRow | None:
        query = select(GpuWatchRow).where(
            GpuWatchRow.id == str(identifier), GpuWatchRow.namespace == self.namespace
        )
        return self.db.scalar(query.with_for_update() if lock else query)

    def by_event(self, identifier: UUID) -> GpuWatchRow | None:
        return self.db.scalar(
            select(GpuWatchRow).where(
                GpuWatchRow.namespace == self.namespace,
                GpuWatchRow.fired_event_id == str(identifier),
            )
        )

    def waiting_count(self) -> int:
        return int(
            self.db.scalar(
                select(func.count())
                .select_from(GpuWatchRow)
                .where(GpuWatchRow.namespace == self.namespace, GpuWatchRow.state == "waiting")
            )
            or 0
        )

    def next_due_at(self) -> datetime | None:
        return self.db.scalar(
            select(func.min(GpuWatchRow.expires_at)).where(
                GpuWatchRow.namespace == self.namespace, GpuWatchRow.state == "waiting"
            )
        )

    def waiting_node(self, owner: UUID, node: str) -> GpuWatchRow | None:
        return self.db.scalar(
            select(GpuWatchRow).where(
                GpuWatchRow.namespace == self.namespace,
                GpuWatchRow.owner_id == str(owner),
                GpuWatchRow.node_id == node,
                GpuWatchRow.state == "waiting",
            )
        )

    def waiting(self) -> tuple[GpuWatchRow, ...]:
        return tuple(
            self.db.scalars(
                select(GpuWatchRow)
                .where(GpuWatchRow.namespace == self.namespace, GpuWatchRow.state == "waiting")
                .order_by(GpuWatchRow.expires_at, GpuWatchRow.id)
                .limit(64)
                .with_for_update(skip_locked=True)
            )
        )

    def page(self, owner: UUID, query: GpuWatchQuery) -> tuple[GpuWatchRow, ...]:
        statement = select(GpuWatchRow).where(
            GpuWatchRow.namespace == self.namespace, GpuWatchRow.owner_id == str(owner)
        )
        if query.state == "waiting":
            statement = statement.where(GpuWatchRow.state == "waiting")
        elif query.state == "history":
            statement = statement.where(GpuWatchRow.state != "waiting")
        if query.before_id is not None:
            before = self.get(query.before_id)
            if before is None or before.owner_id != str(owner):
                return ()
            statement = statement.where(
                or_(
                    GpuWatchRow.created_at < before.created_at,
                    and_(GpuWatchRow.created_at == before.created_at, GpuWatchRow.id < before.id),
                )
            )
        return tuple(
            self.db.scalars(
                statement.order_by(GpuWatchRow.created_at.desc(), GpuWatchRow.id.desc()).limit(
                    query.limit + 1
                )
            )
        )
