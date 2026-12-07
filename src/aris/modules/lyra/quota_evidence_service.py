"""Authorized fixed-snapshot model totals; no current usage or quota writes."""

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import PostedMeasurement, UsagePostingConfiguration
from aris.modules.lyra.ledger_segment_schemas import ledger_read_configuration
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from aris.modules.lyra.method_handoff import verified_method_predecessor
from aris.modules.lyra.quota_evidence_schemas import (
    HistoricalModelUsage,
    HistoricalQuotaEvidence,
    QuotaEvidenceListQuery,
    QuotaEvidencePage,
    QuotaEvidenceSelection,
    quota_evidence_fingerprint,
)
from aris.modules.lyra.recorded_usage import MICROSECOND, RecordedUsageQuery, recorded_usage_metrics
from aris.modules.lyra.window_reader_schemas import WindowPageCursor
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow


class HistoricalQuotaEvidenceService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        timeout_ms: int = 3000,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if type(timeout_ms) is not int or not 100 <= timeout_ms <= 10000:
            raise ValueError("historical quota evidence requires a bounded timeout")
        self.sessions, self.timeout_ms = sessions, timeout_ms
        self.access = AccessService(sessions)
        self.clock = clock or (lambda: datetime.now(UTC))

    def _budget(self, session: Session) -> None:
        transaction_budget(session, 100, 1000, self.timeout_ms)

    @staticmethod
    def _permission(
        actor: ActorContext, selection: QuotaEvidenceSelection | QuotaEvidenceListQuery
    ) -> AccessRequest:
        return AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_own"
            if selection.owner_id == actor.actor_id
            else "usage.read_all",
            scope=AccessScope(type="node", id=selection.node_id),
        )

    def require_access(
        self, actor: ActorContext, selection: QuotaEvidenceSelection | QuotaEvidenceListQuery
    ) -> None:
        """Recheck current access after a consuming domain finishes its own computation."""
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        selection = type(selection).model_validate(selection.model_dump(mode="json"))
        try:
            with self.sessions() as session, session.no_autoflush:
                self._budget(session)
                self.access.require_in_transaction(session, self._permission(actor, selection))
        except DBAPIError as error:
            raise self._failure(error) from None

    @staticmethod
    def _failure(error: DBAPIError) -> DomainError:
        code = database_failure(error)
        return DomainError(
            code if code == "RETRYABLE_DATABASE_ERROR" else "DEPENDENCY_UNAVAILABLE",
            "Historical usage evidence database is unavailable",
            503,
        )

    def list(self, actor: ActorContext, query: QuotaEvidenceListQuery) -> QuotaEvidencePage:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = QuotaEvidenceListQuery.model_validate(query.model_dump(mode="json"))
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            with self.sessions() as session, session.no_autoflush:
                if session.get_bind().dialect.name == "postgresql":
                    session.execute(text("SET TRANSACTION READ ONLY"))
                self._budget(session)
                self.access.require_in_transaction(session, self._permission(actor, query))
                values = UsageWindowRepository(session).quota_selections(query)
                result = QuotaEvidencePage(
                    query=query,
                    items=values[: query.limit],
                    next_cursor=WindowPageCursor(
                        created_at=values[query.limit - 1].created_at,
                        id=values[query.limit - 1].selection.snapshot_id,
                    )
                    if len(values) > query.limit
                    else None,
                )
            self.require_access(actor, query)
            self._deadline(deadline)
            return result
        except DBAPIError as error:
            raise self._failure(error) from None

    @staticmethod
    def _deadline(deadline: float) -> None:
        if monotonic() >= deadline:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Quota evidence budget exceeded", 503)

    def read(
        self, actor: ActorContext, selection: QuotaEvidenceSelection
    ) -> HistoricalQuotaEvidence:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        selection = QuotaEvidenceSelection.model_validate(selection.model_dump(mode="json"))
        permission = self._permission(actor, selection)
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            with self.sessions() as session, session.no_autoflush:
                dialect = session.get_bind().dialect.name
                if dialect == "postgresql":
                    session.execute(
                        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    )
                elif dialect == "sqlite":
                    session.execute(text("BEGIN"))
                else:
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE", "Unsupported evidence database", 503
                    )
                self._budget(session)
                self.access.require_in_transaction(session, permission)
                repo = UsageWindowRepository(session)
                scope = repo.scope(selection.snapshot_id)
                if (
                    scope is None
                    or scope[0] != selection.node_id
                    or scope[1] not in (None, selection.owner_id)
                ):
                    raise DomainError("NOT_FOUND", "Usage snapshot scope is unknown", 404)
                stored = repo.get(selection.snapshot_id)
                if stored is None or stored.fingerprint != selection.expected_snapshot_fingerprint:
                    raise DomainError("CONFLICT", "Usage snapshot fingerprint differs", 409)
                if (
                    stored.window.query.node_id != selection.node_id
                    or stored.window.query.owner_id not in (None, selection.owner_id)
                ):
                    raise DomainError("CONFLICT", "Usage snapshot scope differs", 409)
                result = self._build(session, selection, stored, deadline=deadline)
                self._deadline(deadline)
            # REPEATABLE READ intentionally fixes old facts, not old permissions.
            with self.sessions() as session, session.no_autoflush:
                self._budget(session)
                self.access.require_in_transaction(session, permission)
                self._deadline(deadline)
            return result
        except DBAPIError as error:
            raise self._failure(error) from None
        except ValueError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Historical usage evidence is inconsistent", 503
            ) from None

    def _indexed_models(
        self,
        session: Session,
        selection: QuotaEvidenceSelection,
        stored: StoredUsageWindow,
        *,
        deadline: float,
    ) -> tuple[HistoricalModelUsage, ...]:
        window = stored.window
        reader = LedgerWindowReader(
            self.sessions,
            ledger_read_configuration(selection.node_id),
            clock=self.clock,
            timeout_ms=self.timeout_ms,
        )
        view = reader.read_in_transaction(
            session,
            LedgerWindowQuery(
                node_id=selection.node_id,
                start_at=window.query.start_at,
                end_at=window.query.end_at,
                owner_id=selection.owner_id,
                snapshot=window.ledger,
            ),
            read_at=window.read_at,
            deadline=deadline,
        )
        missing = tuple(
            entry for entry in view.active if entry.posting_configuration_fingerprint is None
        )
        if len(missing) > 256:
            raise DomainError(
                "USAGE_POSTING_CONTEXT_NOT_INDEXED",
                "Historical posting contexts exceed the bounded original detail allowance",
                503,
            )
        configurations = {
            entry.entry_id: entry.posting_configuration_fingerprint
            for entry in view.active
            if entry.posting_configuration_fingerprint is not None
        }
        if missing:
            for original in reader.originals_in_transaction(session, view, missing):
                assert isinstance(original.details, PostedMeasurement)
                configurations[original.id] = original.details.configuration.fingerprint
            self._deadline(deadline)
        totals: dict[str, int] = defaultdict(int)
        predecessor = None
        for entry in view.active:
            start = max(entry.start_at, window.query.start_at)
            end = min(entry.end_at, window.query.end_at)
            expected_config, predecessor = self._recording_method(
                session,
                stored,
                start,
                end,
                predecessor,
            )
            if (
                entry.timing_fingerprint != expected_config.timing_fingerprint
                or configurations[entry.entry_id] != expected_config.fingerprint
            ):
                raise DomainError("CONFLICT", "Usage model timing configuration differs", 409)
            measured = entry.window(selection.node_id)
            duration = (
                min(measured.end_at, window.query.end_at)
                - max(measured.start_at, window.query.start_at)
            ) // MICROSECOND
            totals[measured.model] += duration
        expected = sum(
            cell.microseconds
            for cell in window.cells
            if selection.owner_id in cell.credited_owner_ids
        )
        if sum(totals.values()) != expected:
            raise DomainError("CONFLICT", "Usage model totals differ from verified cells", 409)
        self._deadline(deadline)
        return tuple(
            HistoricalModelUsage(model=model, observed_microseconds=duration)
            for model, duration in sorted(totals.items())
        )

    def _recording_method(
        self,
        session: Session,
        stored: StoredUsageWindow,
        start: datetime,
        end: datetime,
        predecessor: StoredUsageWindow | None,
    ) -> tuple[UsagePostingConfiguration, StoredUsageWindow | None]:
        window = stored.window
        handoff = window.configuration.handoff
        if handoff is not None and start < handoff.cutover.compute_observed_at:
            if end > handoff.cutover.compute_observed_at or start < handoff.prefix_start_at:
                raise DomainError("CONFLICT", "Usage measurement crosses its method boundary", 409)
            if predecessor is None:
                predecessor = verified_method_predecessor(
                    session,
                    window.configuration,
                    window.ledger,
                    window.read_at,
                    sessions=self.sessions,
                )
            return predecessor.window.configuration.recording, predecessor
        return window.configuration.recording, predecessor

    def _build(
        self,
        session: Session,
        selection: QuotaEvidenceSelection,
        stored: StoredUsageWindow,
        *,
        deadline: float,
    ) -> HistoricalQuotaEvidence:
        window = stored.window
        complete = window.coverage == "complete"
        models: tuple[HistoricalModelUsage, ...] | None = None
        total = None
        if complete and window.configuration.method == "indexed_sampled_residency_edges":
            models = self._indexed_models(session, selection, stored, deadline=deadline)
            total = sum(value.observed_microseconds for value in models)
        elif complete:
            entries = UsageLedgerRepository(session).prefix(window.ledger)
            recorded = recorded_usage_metrics(
                RecordedUsageQuery(
                    node_id=selection.node_id,
                    start_at=window.query.start_at,
                    end_at=window.query.end_at,
                    snapshot=window.ledger,
                ),
                owner_id=selection.owner_id,
                head=window.ledger,
                entries=entries,
                read_at=window.read_at,
                anchor=UsageLedgerRepository(session).retained_anchor(selection.node_id),
            )
            total = sum(
                cell.microseconds
                for cell in window.cells
                if selection.owner_id in cell.credited_owner_ids
            )
            by_model: dict[str, int] = defaultdict(int)
            predecessor = None
            for item in recorded.contributions:
                expected_config, predecessor = self._recording_method(
                    session, stored, item.start_at, item.end_at, predecessor
                )
                if (
                    item.timing_fingerprint != expected_config.timing_fingerprint
                    or item.configuration_fingerprint != expected_config.fingerprint
                ):
                    raise DomainError("CONFLICT", "Usage model timing configuration differs", 409)
                by_model[item.model] += item.recorded_microseconds
            if recorded.recorded_microseconds != total:
                raise DomainError("CONFLICT", "Usage model totals differ from verified cells", 409)
            models = tuple(
                HistoricalModelUsage(model=model, observed_microseconds=duration)
                for model, duration in sorted(by_model.items())
            )
        draft = HistoricalQuotaEvidence.model_construct(
            selection=selection,
            window=window.query.model_copy(update={"owner_id": selection.owner_id}),
            captured_at=window.read_at,
            created_at=stored.created_at,
            source_fingerprint=window.source.fingerprint,
            source_ceiling=window.source.highest_committed_seq,
            gpu_count=len(window.configuration.gpu_uuids),
            ledger=window.ledger,
            configuration_fingerprint=window.configuration.fingerprint,
            timing_fingerprint=window.configuration.recording.timing_fingerprint,
            recording_start_at=window.configuration.recording.recording_start_at,
            identity_revision=window.identity_revision,
            coverage=window.coverage,
            source_prefix_complete=window.source_prefix_complete,
            total_usage_microseconds=total,
            models=models,
            snapshot_window_fingerprint=window.fingerprint,
            fingerprint="0" * 64,
        )
        return HistoricalQuotaEvidence.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": quota_evidence_fingerprint(draft)}
        )
