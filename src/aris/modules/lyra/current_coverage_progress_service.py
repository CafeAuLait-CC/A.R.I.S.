"""Current permission checks around a fixed read of nonpersonal source progress."""

from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.current_coverage_progress import (
    CurrentDayCoverageProgress,
    CurrentDayCoverageQuery,
    CurrentDayCoverageState,
)
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository


class CurrentDayCoverageService:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions, self.access = sessions, AccessService(sessions)
        self.clock = clock or (lambda: datetime.now(UTC))

    def read(
        self, actor: ActorContext, query: CurrentDayCoverageQuery
    ) -> CurrentDayCoverageProgress:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = CurrentDayCoverageQuery.model_validate(query.model_dump(mode="json"))
        deadline = monotonic() + 5
        try:
            day = coverage_day_query(
                query.node_id, query.at.astimezone(ZoneInfo(query.timezone)).date(), query.timezone
            )
        except (KeyError, ValueError):
            raise DomainError(
                "VALIDATION_ERROR", "Day progress requires a calendar timezone", 422
            ) from None
        access = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_own",
            scope=AccessScope(type="node", id=query.node_id),
        )
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                transaction_budget(db, 100, 1000, 5000)
                self.access.require_in_transaction(db, access)
                now = self.clock()
                if now.tzinfo is None or now.utcoffset() is None or query.at > now:
                    raise DomainError("VALIDATION_ERROR", "Day progress time is not reached", 422)
                state = CoverageStreamRepository(db).get(
                    coverage_day_id(query.expected_configuration_fingerprint, day)
                )
                status: CurrentDayCoverageState = "not_started"
                processed = None
                pending = None
                unknown = None
                if state is not None:
                    if (
                        state.plan.configuration.fingerprint
                        != query.expected_configuration_fingerprint
                        or state.plan.request.query != day
                    ):
                        raise DomainError("CONFLICT", "Day progress configuration differs", 409)
                    position = UsageTraceRepository(db).position(state.plan.configuration.trace)
                    through = state.position.source.revision if state.position.source else 0
                    if position.revision < through:
                        raise DomainError(
                            "CONFLICT", "Day progress source is ahead of its consumer", 409
                        )
                    pending = position.revision - through
                    processed = state.position.covered_until
                    unknown = state.position.has_unknown
                    status = (
                        "requires_review"
                        if state.position.requires_rebuild
                        else "processing"
                        if pending or state.position.revision == 0
                        else "newer_than_usage_read"
                        if state.position.updated_at > query.at
                        else "captured"
                    )
                draft = CurrentDayCoverageProgress.model_construct(
                    query=query,
                    day=day,
                    processed_until=processed,
                    pending_batches=pending,
                    has_unknown=unknown,
                    state=status,
                    read_at=now,
                    fingerprint="0" * 64,
                )
                result = CurrentDayCoverageProgress.model_validate(
                    {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
                )
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 5000)
                self.access.require_in_transaction(db, access)
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Day progress read budget exceeded", 503
                )
            return result
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current day progress database is unavailable", 503
            ) from None
