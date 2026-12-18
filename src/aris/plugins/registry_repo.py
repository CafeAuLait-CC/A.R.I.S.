import hashlib
from uuid import UUID

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.orm import Session

from aris.plugins.registry_models import ReadWorkflowHistoryRow, ReadWorkflowRow


class ReadWorkflowRepository:
    def __init__(self, db: Session, namespace: str) -> None:
        self.db, self.namespace = db, namespace

    def lock_registry(self) -> None:
        if self.db.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(("aris.read-workflows/" + self.namespace).encode()).digest()[:8],
                "big",
                signed=True,
            )
            self.db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def get(self, plugin_id: str, *, lock: bool = False) -> ReadWorkflowRow | None:
        query = select(ReadWorkflowRow).where(
            ReadWorkflowRow.namespace == self.namespace, ReadWorkflowRow.plugin_id == plugin_id
        )
        return self.db.scalar(
            query.with_for_update().execution_options(populate_existing=True) if lock else query
        )

    def enabled_pairs(
        self, keys: set[tuple[str, int]]
    ) -> tuple[tuple[ReadWorkflowRow, ReadWorkflowHistoryRow], ...]:
        """One owner's visible page only. Each historical key is unique in this namespace."""
        if not keys:
            return ()
        if len(keys) > 20:
            raise ValueError("Expected one bounded subscription page")
        current, prior = ReadWorkflowRow, ReadWorkflowHistoryRow
        query = (
            select(current, prior)
            .join(
                prior,
                (current.namespace == prior.namespace) & (current.plugin_id == prior.plugin_id),
            )
            .where(
                current.namespace == self.namespace,
                current.state == "enabled",
                tuple_(prior.plugin_id, prior.revision).in_(sorted(keys)),
            )
            .execution_options(populate_existing=True)
        )
        return tuple((row, history) for row, history in self.db.execute(query))

    def catalog(self, *, enabled_only: bool = False) -> tuple[ReadWorkflowRow, ...]:
        query = select(ReadWorkflowRow).where(ReadWorkflowRow.namespace == self.namespace)
        if enabled_only:
            query = query.where(ReadWorkflowRow.state == "enabled")
        return tuple(self.db.scalars(query.order_by(ReadWorkflowRow.plugin_id).limit(65)))

    def count(self, *, enabled_only: bool = False) -> int:
        query = (
            select(func.count())
            .select_from(ReadWorkflowRow)
            .where(ReadWorkflowRow.namespace == self.namespace)
        )
        if enabled_only:
            query = query.where(ReadWorkflowRow.state == "enabled")
        return self.db.scalar(query) or 0

    def operation(self, command_id: UUID) -> ReadWorkflowHistoryRow | None:
        return self.db.get(ReadWorkflowHistoryRow, str(command_id))

    def revision(self, plugin_id: str, revision: int) -> ReadWorkflowHistoryRow | None:
        return self.db.scalar(
            select(ReadWorkflowHistoryRow).where(
                ReadWorkflowHistoryRow.namespace == self.namespace,
                ReadWorkflowHistoryRow.plugin_id == plugin_id,
                ReadWorkflowHistoryRow.revision == revision,
            )
        )

    def history(
        self, plugin_id: str, before: int | None, limit: int
    ) -> tuple[ReadWorkflowHistoryRow, ...]:
        query = select(ReadWorkflowHistoryRow).where(
            ReadWorkflowHistoryRow.namespace == self.namespace,
            ReadWorkflowHistoryRow.plugin_id == plugin_id,
        )
        if before is not None:
            query = query.where(ReadWorkflowHistoryRow.revision < before)
        return tuple(
            self.db.scalars(query.order_by(ReadWorkflowHistoryRow.revision.desc()).limit(limit))
        )

    def add(self, row: ReadWorkflowRow | ReadWorkflowHistoryRow) -> None:
        self.db.add(row)
