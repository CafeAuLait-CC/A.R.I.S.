"""Store reviewed historical shared residency without changing its report or posting usage."""

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, owned_transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.saved_day_sources import SavedDaySourcesService
from aris.modules.lyra.shared_day_seal_repo import (
    SharedDaySeal,
    SharedDaySealRepository,
    SharedDaySealRequest,
)

__all__ = ["SharedDaySeal", "SharedDaySealRequest", "SharedDaySealService"]


class SharedDaySealService:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions = sessions
        self.clock = clock or (lambda: datetime.now(UTC))
        self.sources = SavedDaySourcesService(sessions, clock=self.clock)

    def read_in_transaction(
        self, db: Session, actor: ActorContext, request: SharedDaySealRequest
    ) -> SharedDaySeal:
        actor = ActorContext(actor_id=actor.actor_id, request_id=actor.request_id)
        request = SharedDaySealRequest.model_validate(request.model_dump())
        self.sources.require_shared_review(db, actor, request.source.node_id)
        value = SharedDaySealRepository(db).existing(request)
        if value is None:
            raise DomainError("NOT_FOUND", "No sealed evidence for this day and source range", 404)
        self.sources.require_shared_review(db, actor, request.source.node_id)
        return value

    def seal(self, actor: ActorContext, request: SharedDaySealRequest) -> SharedDaySeal:
        """The caller supplies a reviewed fingerprint; the payload always comes from the archive."""
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                else:
                    db.execute(text("BEGIN IMMEDIATE"))
                with owned_transaction_budget(db, 1000, 3000, 30000):
                    result = self.seal_in_transaction(db, actor, request)
                    commit_owned_transaction(db)
                    return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Shared evidence storage is unavailable", 503
            ) from None

    def seal_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        request: SharedDaySealRequest,
        *,
        on_created: Callable[[], None] | None = None,
    ) -> SharedDaySeal:
        """Validate and store the evidence atomically with the caller's audit and confirmation."""
        actor = ActorContext(actor_id=actor.actor_id, request_id=actor.request_id)
        request = SharedDaySealRequest.model_validate(request.model_dump())
        self.sources.require_shared_review(db, actor, request.source.node_id)
        repo = SharedDaySealRepository(db)
        prior = repo.existing(request)
        if prior is not None:
            self.sources.require_shared_review(db, actor, request.source.node_id)
            return prior
        evidence = self.sources.shared_evidence_in_transaction(
            db, actor, request.source, protect_originals=True
        )
        if evidence.fingerprint != request.expected_evidence_fingerprint:
            raise DomainError(
                "CONFLICT",
                "The recomputed shared evidence differs from the reviewed result",
                409,
            )
        # Original source protection precedes the snapshot lock. Concurrent seals of
        # the same day then compare against the preceding commit under READ COMMITTED.
        repo.lock_day(request.source)
        prior = repo.existing(request)
        self.sources.require_shared_review(db, actor, request.source.node_id)
        if prior is not None:
            return prior
        now = self.clock()
        if now.utcoffset() is None or now < evidence.as_of:
            raise DomainError("CONFLICT", "Seal time precedes its original evidence", 409)
        repo.require_live_detail(request.source)
        try:
            result = repo.add(evidence, actor, now)
        except IntegrityError as error:
            constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
            if (
                constraint == "usage_shared_day_sealed_cells_pkey"
                or "UNIQUE constraint failed: usage_shared_day_sealed_cells." in str(error.orig)
            ):
                raise DomainError(
                    "CONFLICT", "An original shared interval already belongs to another seal", 409
                ) from None
            raise DomainError(
                database_failure(error), "Shared evidence could not be sealed", 503
            ) from None
        if on_created is not None:
            on_created()
        return result
