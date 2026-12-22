"""Currently-authorized statistics using bounded window indexes, with no index writes."""

from collections.abc import Callable
from datetime import datetime
from time import monotonic
from typing import Literal, TypeVar
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.continuous_usage import (
    ContinuousUsageHistory,
    UsageRowContext,
    continuous_usage_history,
)
from aris.modules.lyra.indexed_usage_history import (
    IndexedUsageSummary,
    indexed_usage_history,
    indexed_usage_summary,
)
from aris.modules.lyra.ledger_repo import inconsistent
from aris.modules.lyra.ledger_segment_schemas import (
    LedgerSegmentConfiguration,
    ledger_read_configuration,
)
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery, LedgerWindowRead
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from aris.modules.lyra.recorded_model_totals import RecordedModelTotals, recorded_model_totals
from aris.modules.lyra.usage_history import UsageHistory, UsageHistoryQuery
from aris.modules.lyra.usage_history_service import UsageHistoryService

_Result = TypeVar("_Result")


class IndexedUsageHistoryService(UsageHistoryService):
    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        clock: Callable[[], datetime] | None = None,
        timeout_ms: int = 3000,
        index_configuration: Callable[
            [str], LedgerSegmentConfiguration
        ] = ledger_read_configuration,
    ) -> None:
        super().__init__(sessions, clock=clock, timeout_ms=timeout_ms)
        self.index_configuration = index_configuration

    def model_totals(self, actor: ActorContext, query: UsageHistoryQuery) -> RecordedModelTotals:
        """Public own-only model evidence, with a fresh authorization after its snapshot."""
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = UsageHistoryQuery.model_validate(query.model_dump(mode="json"))
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                result = self.model_totals_in_transaction(db, actor, query)
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.timeout_ms)
                self.access.require_in_transaction(db, self.access_request(actor, query, "mine"))
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Model total read budget exceeded", 503
                )
            return result
        except DBAPIError as error:
            code = database_failure(error)
            raise DomainError(
                code if code == "RETRYABLE_DATABASE_ERROR" else "DEPENDENCY_UNAVAILABLE",
                "Recorded model database is unavailable",
                503,
            ) from None

    def model_totals_in_transaction(
        self, db: Session, actor: ActorContext, query: UsageHistoryQuery
    ) -> RecordedModelTotals:
        """Own totals. The snapshot owner must reauthorize before returning them."""
        return self._authorized_read(
            db,
            actor,
            query,
            mode="mine",
            owner_id=None,
            reduce=lambda view: recorded_model_totals(query, view),
        )

    def _window_in_transaction(
        self,
        session: Session,
        query: UsageHistoryQuery,
        *,
        owner_id: UUID | None,
        deadline: float,
        read_at: datetime | None = None,
    ) -> LedgerWindowRead:
        reader = LedgerWindowReader(
            self.sessions,
            self.index_configuration(query.node_id),
            clock=self.clock,
            timeout_ms=self.timeout_ms,
        )
        return reader.read_in_transaction(
            session,
            LedgerWindowQuery(**query.model_dump(exclude={"timezone"}), owner_id=owner_id),
            read_at=read_at,
            deadline=deadline,
        )

    def read_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        query: UsageHistoryQuery,
        *,
        mode: Literal["mine", "node"] = "mine",
        owner_id: UUID | None = None,
    ) -> UsageHistory:
        return self._authorized_read(
            session,
            actor,
            query,
            mode=mode,
            owner_id=owner_id,
            reduce=lambda window: indexed_usage_history(query, window),
        )

    def summary_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        query: UsageHistoryQuery,
        *,
        mode: Literal["mine", "node"] = "mine",
        owner_id: UUID | None = None,
    ) -> IndexedUsageSummary:
        return self._authorized_read(
            session,
            actor,
            query,
            mode=mode,
            owner_id=owner_id,
            reduce=lambda window: indexed_usage_summary(query, window),
        )

    def read_continuous_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        query: UsageHistoryQuery,
        *,
        mode: Literal["mine", "node"] = "mine",
        owner_id: UUID | None = None,
        read_at: datetime | None = None,
    ) -> ContinuousUsageHistory:
        return self._authorized_read(
            session,
            actor,
            query,
            mode=mode,
            owner_id=owner_id,
            data_time=read_at,
            reduce=lambda window: continuous_usage_history(
                indexed_usage_history(query, window),
                tuple(
                    UsageRowContext(entry.entry_id, entry.fingerprint, entry.timing_fingerprint)
                    for entry in window.active
                ),
            ),
        )

    def read_frozen_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        query: UsageHistoryQuery,
        *,
        read_at: datetime,
        mode: Literal["mine", "node"] = "mine",
        owner_id: UUID | None = None,
    ) -> UsageHistory:
        if query.snapshot is None:
            raise DomainError("VALIDATION_ERROR", "Frozen history requires its original head", 422)
        return self._authorized_read(
            session,
            actor,
            query,
            mode=mode,
            owner_id=owner_id,
            data_time=read_at,
            reduce=lambda window: indexed_usage_history(query, window),
        )

    def _authorized_read(
        self,
        session: Session,
        actor: ActorContext,
        query: UsageHistoryQuery,
        *,
        mode: Literal["mine", "node"],
        owner_id: UUID | None,
        reduce: Callable[[LedgerWindowRead], _Result],
        data_time: datetime | None = None,
    ) -> _Result:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = UsageHistoryQuery.model_validate(query.model_dump(mode="json"))
        if mode not in ("mine", "node") or (mode == "mine" and owner_id is not None):
            raise DomainError("VALIDATION_ERROR", "Invalid usage history scope", 422)
        owner_id = actor.actor_id if mode == "mine" else owner_id
        access = self.access_request(actor, query, mode)
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            with session.no_autoflush:
                transaction_budget(
                    session, min(100, self.timeout_ms), min(1000, self.timeout_ms), self.timeout_ms
                )
                self.access.require_in_transaction(session, access)
                view = (
                    self._window_in_transaction(
                        session, query, owner_id=owner_id, deadline=deadline
                    )
                    if data_time is None
                    else self._window_in_transaction(
                        session, query, owner_id=owner_id, deadline=deadline, read_at=data_time
                    )
                )
                result = reduce(view)
                self.access.require_in_transaction(session, access)
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "History read budget exceeded", 503
                    )
                return result
        except DBAPIError as error:
            code = database_failure(error)
            raise DomainError(
                code if code == "RETRYABLE_DATABASE_ERROR" else "DEPENDENCY_UNAVAILABLE",
                "Usage history database is unavailable",
                503,
            ) from None
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent() from None
