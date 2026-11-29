"""Public Lyra capture for a caller-owned, bounded admission transaction."""

from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import database_failure
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.current_period_schemas import CurrentPeriodCoverageRequest
from aris.modules.lyra.current_period_service import CurrentPeriodCoverageService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.quota_capture_schemas import CapturedQuotaInputs
from aris.modules.lyra.usage_history import UsageHistoryQuery


class CurrentQuotaCaptureService:
    def __init__(
        self,
        history: IndexedUsageHistoryService,
        coverage: CurrentPeriodCoverageService,
        configurations: tuple[ProcessingCoverageConfiguration, ...],
        *,
        clock: Callable[[], datetime] | None = None,
        timeout_seconds: int = 12,
    ) -> None:
        if (
            type(timeout_seconds) is not int
            or not 1 <= timeout_seconds <= 15
            or not 1 <= len(configurations) <= 8
            or len({cfg.trace.node_id for cfg in configurations}) != len(configurations)
        ):
            raise ValueError("Quota capture requires bounded explicit node configurations")
        self.configurations = tuple(
            ProcessingCoverageConfiguration.model_validate(cfg.model_dump(mode="json"))
            for cfg in configurations
        )
        self.history, self.coverage = history, coverage
        self.access = AccessService(history.sessions)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.timeout_seconds = timeout_seconds

    def _now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Quota capture clock requires a timezone")
        return value.astimezone(UTC)

    @staticmethod
    def _caller_budget(db: Session) -> None:
        if db.get_bind().dialect.name != "postgresql":
            return
        settings: dict[str, str] = {
            row[0]: row[1]
            for row in db.execute(
                text(
                    "SELECT name,setting FROM pg_settings WHERE name IN "
                    "('transaction_isolation','lock_timeout','statement_timeout','transaction_timeout')"
                )
            ).all()
        }
        lock, statement, transaction = (
            int(settings[name])
            for name in ("lock_timeout", "statement_timeout", "transaction_timeout")
        )
        if (
            settings["transaction_isolation"] != "read committed"
            or not 0 < lock < statement < transaction <= 30000
            or lock > 6000
            or statement > 10000
        ):
            raise DomainError(
                "NOT_EVALUATED", "Quota capture requires a bounded fresh transaction", 503
            )

    def capture_in_transaction(
        self, db: Session, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> CapturedQuotaInputs:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        request = CurrentPeriodCoverageRequest.model_validate(request.model_dump(mode="json"))
        if request.configuration not in self.configurations or request.ledger_anchor is not None:
            raise DomainError(
                "CONFLICT", "Quota capture differs from its configured node source", 409
            )
        query = request.query
        access = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_own",
            scope=AccessScope(type="node", id=query.node_id),
        )
        deadline = monotonic() + self.timeout_seconds
        try:
            self._caller_budget(db)
            self.access.require_in_transaction(db, access)
            ledger = UsageLedgerRepository(db)
            # Use the normal writer's node key, inheriting the explicitly bounded
            # outer transaction. No Nova query depends on Lyra's private tables.
            ledger.lock("node", query.node_id, timeout_ms=None)
            head = ledger.head(query.node_id)
            if monotonic() >= deadline:
                raise DomainError("RETRYABLE_DATABASE_ERROR", "Quota capture budget elapsed", 503)
            residency = self.history.model_totals(
                actor,
                UsageHistoryQuery(
                    node_id=query.node_id,
                    start_at=query.start_at,
                    end_at=query.end_at,
                    timezone=query.timezone,
                    snapshot=head,
                ),
            )
            coverage = self.coverage.read(
                actor,
                request.model_copy(update={"ledger_anchor": head}),
                deadline=deadline,
            )
            if ledger.head(query.node_id) != head:
                raise DomainError("CONFLICT", "Quota source changed during its capture", 409)
            self.access.require_in_transaction(db, access)
            if monotonic() >= deadline:
                raise DomainError("RETRYABLE_DATABASE_ERROR", "Quota capture budget elapsed", 503)
            draft = CapturedQuotaInputs.model_construct(
                residency=residency,
                coverage=coverage,
                frozen_head=head,
                captured_at=self._now(),
                fingerprint="0" * 64,
            )
            return CapturedQuotaInputs.model_validate(
                {
                    **draft.model_dump(mode="json"),
                    "fingerprint": draft.content_fingerprint(),
                }
            )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Quota evidence is unavailable", 503
            ) from None

    def verify_in_transaction(
        self, db: Session, actor: ActorContext, captured: CapturedQuotaInputs
    ) -> None:
        """Recheck current permission/head/progress before the owner commits admission."""
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        captured = CapturedQuotaInputs.model_validate(captured.model_dump(mode="json"))
        coverage = captured.coverage
        config = next(
            (
                cfg
                for cfg in self.configurations
                if cfg.fingerprint == coverage.configuration_fingerprint
            ),
            None,
        )
        if config is None or captured.residency.owner_id != actor.actor_id:
            raise DomainError("CONFLICT", "Quota verification source or owner differs", 409)
        now = self._now()
        if not 0 <= (now - captured.captured_at).total_seconds() <= self.timeout_seconds:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Quota capture is no longer current", 503)
        try:
            self._caller_budget(db)
            self.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=actor.actor_id,
                    permission="usage.read_own",
                    scope=AccessScope(type="node", id=coverage.query.node_id),
                ),
            )
            ledger = UsageLedgerRepository(db)
            ledger.lock("node", coverage.query.node_id, timeout_ms=None)
            if ledger.head(coverage.query.node_id) != captured.frozen_head:
                raise DomainError("RETRYABLE_CONFLICT", "Quota ledger head changed", 503)
            part = coverage.parts[-1]
            if part.source != "current_day":
                return
            day = coverage_day_query(
                coverage.query.node_id,
                part.start_at.astimezone(ZoneInfo(coverage.query.timezone)).date(),
                coverage.query.timezone,
            )
            current = CoverageStreamRepository(db).get(coverage_day_id(config.fingerprint, day))
            if (current is not None and current.position.requires_rebuild) or (
                part.source_fingerprint is not None
                and (current is None or current.position.fingerprint != part.source_fingerprint)
            ):
                raise DomainError("RETRYABLE_CONFLICT", "Quota source progress changed", 503)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Quota verification is unavailable", 503
            ) from None
