"""Verify only a captured day's own gaps using the existing source/identity rules."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.daily_session_occupancy import DailySessionOccupancy, clip_session_occupancy
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.session_occupancy import SessionOccupancyRule
from aris.modules.lyra.session_occupancy_service import SessionOccupancyService
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery


class CapturedSessionRequest(IntervalContract):
    query: UsageWindowQuery
    ledger: UsageLedgerHead
    captured_at: AwareDatetime
    identity_revision: int | None = Field(default=None, ge=1)
    origin_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def fixed_capture(self) -> "CapturedSessionRequest":
        if (
            self.query.owner_id is not None
            or self.query.node_id != self.ledger.node_id
            or self.query.end_at > self.captured_at
            or self.query.end_at - self.query.start_at > timedelta(hours=26)
        ):
            raise ValueError("Captured session evidence requires one fixed bounded node window")
        return self


def captured_session_fingerprint(value: DailySessionOccupancy) -> str:
    return trace_fingerprint("captured_session_evidence", canonical_trace(value))


class CurrentCapturedSessionService:
    def __init__(
        self,
        history: IndexedUsageHistoryService,
        occupancy: SessionOccupancyService,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.history, self.occupancy = history, occupancy
        self.clock = clock or (lambda: datetime.now(UTC))

    def read(
        self, actor: ActorContext, request: CapturedSessionRequest, *, deadline: float
    ) -> DailySessionOccupancy:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        request = CapturedSessionRequest.model_validate(request.model_dump(mode="json"))
        query = request.query
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None or request.captured_at > now:
            raise DomainError("VALIDATION_ERROR", "Session capture is not reached", 422)
        padding = timedelta(seconds=SessionOccupancyRule().maximum_interruption_seconds)
        history_query = UsageHistoryQuery(
            node_id=query.node_id,
            start_at=query.start_at - padding,
            end_at=min(query.end_at + padding, request.captured_at),
            timezone=query.timezone,
            snapshot=request.ledger,
        )
        access = self.history.access_request(actor, history_query, "mine")
        if monotonic() >= deadline:
            raise DomainError(
                "RETRYABLE_DATABASE_ERROR", "Session evidence read budget exceeded", 503
            )
        try:
            # The parent holds an immutable capture reference. This independent
            # read keeps an optional source timeout from aborting its coverage TX.
            with self.history.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                view = self.history.read_continuous_in_transaction(
                    db,
                    actor,
                    history_query,
                    mode="mine",
                    read_at=request.captured_at,
                )
                # Idle captures may lack a frozen revision. Bound earlier gaps
                # as unknown without borrowing a newer identity mapping.
                if request.identity_revision is None and view.gaps:
                    summary = self.occupancy.unverified_identity(view)
                else:
                    summary = self.occupancy.read_in_transaction(
                        db,
                        view,
                        deadline=deadline,
                        identity_revision=request.identity_revision,
                        freeze_identity=request.identity_revision is not None,
                    )
                result = clip_session_occupancy(view, summary, query.start_at, query.end_at)
            with self.history.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.history.access.require_in_transaction(db, access)
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Session evidence read budget exceeded", 503
                )
            return result
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Session evidence database is unavailable", 503
            ) from None
