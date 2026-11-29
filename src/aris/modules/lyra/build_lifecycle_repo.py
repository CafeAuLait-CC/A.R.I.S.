"""Build admission and abandonment serialize through a durable row, including old RR readers."""

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import Insert as PGInsert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import Insert as SQLiteInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.build_abandonment_schemas import AbandonedCoverageBuild
from aris.modules.lyra.build_lifecycle_models import CoverageBuildLifecycleRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


class BuildLifecycleRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _value(self, id: UUID, *, locked: bool) -> AbandonedCoverageBuild | None:
        row = CoverageBuildLifecycleRow
        query = select(row.id, row.state, row.canonical_abandonment).where(row.id == str(id))
        value = self.session.execute(query.with_for_update() if locked else query).one_or_none()
        if value is None or (value.state == "active" and value.canonical_abandonment is None):
            return None
        try:
            raw = value.canonical_abandonment
            if value.state != "abandoned" or raw is None or len(raw.encode()) > 8192:
                raise ValueError("invalid build disposition")
            receipt = AbandonedCoverageBuild.model_validate_json(raw)
            if str(receipt.request.plan_id) != value.id or canonical_trace(receipt) != raw:
                raise ValueError("build disposition binding differs")
            return receipt
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Build disposition is inconsistent", 503
            ) from None

    def lock(self, id: UUID) -> AbandonedCoverageBuild | None:
        dialect = self.session.get_bind().dialect.name
        statement: PGInsert | SQLiteInsert
        if dialect == "postgresql":
            statement = pg_insert(CoverageBuildLifecycleRow)
        elif dialect == "sqlite":
            statement = sqlite_insert(CoverageBuildLifecycleRow)
        else:
            raise RuntimeError("Unsupported coverage build database")
        statement = statement.values(id=str(id), state="active", canonical_abandonment=None)
        self.session.execute(statement.on_conflict_do_nothing(index_elements=["id"]))
        # FOR UPDATE makes a pre-abandonment repeatable-read snapshot fail with
        # serialization error instead of overlooking a newly committed tombstone.
        return self._value(id, locked=True)

    def require_active(self, id: UUID, *, locked: bool = False) -> None:
        value = self.lock(id) if locked else self._value(id, locked=False)
        if value is not None:
            raise DomainError("COVERAGE_BUILD_ABANDONED", "This unfinished build was stopped", 410)

    def abandoned(self, id: UUID) -> AbandonedCoverageBuild | None:
        return self._value(id, locked=False)

    def abandoned_ids(self, ids: tuple[UUID, ...]) -> frozenset[UUID]:
        if len(ids) > 128:
            raise ValueError("Abandoned build inventory requires a bounded batch")
        row = CoverageBuildLifecycleRow
        return frozenset(
            UUID(id)
            for id in self.session.scalars(
                select(row.id).where(
                    row.id.in_(tuple(str(id) for id in ids)), row.state == "abandoned"
                )
            )
        )

    def append_abandonment(self, value: AbandonedCoverageBuild) -> None:
        result = self.session.execute(
            update(CoverageBuildLifecycleRow)
            .where(
                CoverageBuildLifecycleRow.id == str(value.request.plan_id),
                CoverageBuildLifecycleRow.state == "active",
            )
            .values(state="abandoned", canonical_abandonment=canonical_trace(value))
            .returning(CoverageBuildLifecycleRow.id)
        )
        if result.scalar_one_or_none() != str(value.request.plan_id):
            raise DomainError("CONFLICT", "Coverage build disposition changed", 409)
