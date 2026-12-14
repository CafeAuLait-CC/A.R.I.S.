"""Seal a genuine replaced consumer; deletion still belongs to normal week maintenance."""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.time import natural_week_start_utc
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext
from aris.modules.lyra.coverage_day_retirement_repo import lock_coverage_day_source
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.method_closure_schemas import AccountingHandoffClosure
from aris.modules.lyra.method_handoff import verified_method_predecessor
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.vega.archive_guard_service import try_lock_archive_retirement_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class AccountingSourceClosureService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        on_closed: Callable[[Session, AccountingHandoffClosure], None] | None = None,
    ) -> None:
        self.sessions, self.on_closed = sessions, on_closed

    def seal(
        self,
        context: BuildProofMaintenanceContext,
        configuration: ProcessingCoverageConfiguration,
        *,
        before: datetime,
        timezone: str,
        now: datetime,
    ) -> AccountingHandoffClosure | None:
        """Return a new closure once; an exact prior seal is a no-op, not repeated work."""
        config = ProcessingCoverageConfiguration.model_validate(configuration.model_dump())
        handoff = config.handoff
        if handoff is None:
            return None
        if any(t.utcoffset() is None for t in (before, now)):
            raise ValueError("Accounting source closure needs aware clocks")
        zone = ZoneInfo(timezone)
        cutover_week = handoff.cutover.compute_observed_at.astimezone(zone).date()
        boundary_week = before.astimezone(zone).date()
        if (
            before > now
            or cutover_week >= boundary_week
            or natural_week_start_utc(before.isoformat(), timezone, 0)
            != before.astimezone(UTC).isoformat()
        ):
            raise DomainError("CONFLICT", "Accounting handoff week has not closed", 409)
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN IMMEDIATE"))
                transaction_budget(db, 1000, 2000, 10000)
                return self._seal(db, context, config, before, now, timezone)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Accounting closure database is unavailable", 503
            ) from None

    def _seal(
        self,
        db: Session,
        context: BuildProofMaintenanceContext,
        config: ProcessingCoverageConfiguration,
        before: datetime,
        now: datetime,
        timezone: str,
    ) -> AccountingHandoffClosure | None:
        handoff = config.handoff
        assert handoff is not None
        traces, repo = UsageTraceRepository(db), AccountingClosureRepository(db)
        prior = repo.for_successor(config.fingerprint)
        if prior is not None:
            if prior.successor != config:
                raise DomainError("CONFLICT", "Accounting successor differs", 409)
            repo.require_position(prior, traces.position(prior.predecessor.trace))
            return None
        successor_position = traces.position(config.trace)
        prefix = SourcePrefixRepository(db).eligible(
            config.trace, before, successor_position.revision
        )
        if prefix is None or prefix.reference().last_seq <= handoff.cutover.seq:
            return None
        # Inspect the immutable prefix to learn the exact old consumer; only the
        # full verifier below grants authority. Its raw cutover must still exist.
        from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository

        original = UsageWindowRepository(db).get(handoff.snapshot_id)
        if original is None:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Preserved accounting prefix is missing", 503
            )
        old = original.window.configuration
        if original.window.query.timezone != timezone:
            raise DomainError("CONFLICT", "Accounting closure calendar differs", 409)
        traces.lock("consumer", old.trace.consumer_id)
        prior = repo.get(old.trace.consumer_id)
        if prior is not None:
            if prior.predecessor != old or prior.successor != config:
                raise DomainError(
                    "CONFLICT", "Accounting source already has another successor", 409
                )
            repo.require_position(prior, traces.position(old.trace))
            return None
        lock_coverage_day_source(db, old.fingerprint, shared=False)
        inventory = RetentionRepository(db)
        ids = inventory.pending_coverage_stream_ids(old.trace.node_id, 65)
        if len(ids) > 64:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Coverage source closure exceeds its budget", 503
            )
        streams = CoverageStreamRepository(db)
        replaced = []
        for id in ids:
            stream = streams.get(id)
            if stream is None:
                raise DomainError("CONFLICT", "Coverage source disappeared", 409)
            if stream.plan.configuration.trace.consumer_id == old.trace.consumer_id:
                streams.lock(id)
                current = streams.get(id)
                if current != stream:
                    raise DomainError("CONFLICT", "Coverage source changed while sealing", 409)
                replaced.append(stream)
        if len(replaced) > 1:
            raise DomainError(
                "CONFLICT", "Accounting closure requires one exact cutover journal", 409
            )
        try_lock_archive_retirement_in_transaction(
            db, UsageArchiveHeadQuery(agent_id=old.trace.agent_id, node_id=old.trace.node_id)
        )
        inventory.lock_pending_sources(shared=False)
        ledger = UsageLedgerRepository(db)
        ledger.lock("node", old.trace.node_id)
        saved = verified_method_predecessor(
            db, config, ledger.head(old.trace.node_id), now, sessions=self.sessions
        )
        if saved != original:
            raise DomainError("CONFLICT", "Accounting predecessor changed while sealing", 409)
        position = traces.position(old.trace)
        successor_position = traces.position(config.trace)
        prefix = SourcePrefixRepository(db).eligible(
            config.trace, before, successor_position.revision
        )
        if prefix is None:
            return None
        draft = AccountingHandoffClosure.model_construct(
            predecessor=old,
            successor=config,
            position=position,
            successor_prefix=prefix.reference(),
            superseded_stream=replaced[0] if replaced else None,
            before=before,
            created_at=now,
            event_id=uuid5(NAMESPACE_URL, "aris.accounting-source-closure:" + config.fingerprint),
            fingerprint="0" * 64,
        )
        try:
            value = AccountingHandoffClosure.model_validate(
                {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
            )
        except ValueError:
            raise DomainError(
                "CONFLICT", "Accounting handoff cannot close this source state", 409
            ) from None
        payload = {
            "consumer_id": old.trace.consumer_id,
            "successor_consumer_id": config.trace.consumer_id,
            "node_id": old.trace.node_id,
            "cutover_seq": handoff.cutover.seq,
            "fingerprint": value.fingerprint,
            "original_processed_through_seq": position.after_seq,
            "superseded_stream_id": str(replaced[0].plan.request.id) if replaced else None,
        }
        db.add(
            DomainEvent(
                event_id=str(value.event_id),
                event_type="lyra.usage.accounting_source_sealed",
                event_version=1,
                aggregate_type="usage_accounting_source_closure",
                aggregate_id=old.trace.consumer_id,
                aggregate_version=1,
                occurred_at=now,
                recorded_at=now,
                actor=context.actor,
                correlation_id=context.request_id,
                causation_id=str(handoff.snapshot_id),
                payload=payload,
            )
        )
        db.add(OutboxEntry(event_id=str(value.event_id), created_at=now))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=context.actor,
                action="lyra.usage.accounting_source.sealed",
                target=old.trace.consumer_id,
                request_id=context.request_id,
                changes={k: v for k, v in payload.items() if v is not None},
                recorded_at=now,
            )
        )
        db.flush()
        repo.append(value)
        db.flush()
        if self.on_closed is not None:
            self.on_closed(db, value)
        commit_owned_transaction(db)
        return value
