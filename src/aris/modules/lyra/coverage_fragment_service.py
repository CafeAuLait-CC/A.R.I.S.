"""Capture a compact verified source segment atomically; no scheduler or quota activation."""

from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction, transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.coverage_day_retirement_repo import (
    CoverageDayRetirementRepository,
    lock_coverage_day_source,
)
from aris.modules.lyra.coverage_fragment import (
    CoverageFragmentReceipt,
    StoredCoverageFragment,
    sampled_coverage_fragment,
)
from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
from aris.modules.lyra.coverage_schemas import (
    ProcessingCoverageConfiguration,
    ProcessingCoverageRequest,
)
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_segment_schemas import ledger_read_configuration
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from aris.modules.lyra.method_handoff import apply_method_handoff
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext


class FragmentLedgerBusy(DomainError):
    """Only a fixed fragment's node advisory lock timed out. The caller must roll back."""

    def __init__(self) -> None:
        super().__init__("RETRYABLE_DATABASE_ERROR", "Fragment database ledger is busy", 503)


class CoverageFragmentService:
    def __init__(self, coverage: ProcessingCoverageService) -> None:
        self.coverage, self.sessions = coverage, coverage.sessions

    def exact(self, id: UUID) -> StoredCoverageFragment:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.coverage.timeout_ms)
                value = CoverageFragmentRepository(db).get(id)
                if value is None:
                    raise DomainError("NOT_FOUND", "Coverage fragment not found", 404)
                return value
        except DBAPIError as error:
            raise self.coverage._failure(error) from None

    def record(
        self, context: UsageTraceConsumeContext, request: ProcessingCoverageRequest
    ) -> CoverageFragmentReceipt:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.coverage.timeout_ms)
                result = self.record_in_transaction(db, context, request)
                commit_owned_transaction(db)
                return result
        except DBAPIError as error:
            raise self.coverage._failure(error) from None

    def record_in_transaction(
        self,
        db: Session,
        context: UsageTraceConsumeContext,
        request: ProcessingCoverageRequest,
        *,
        fixed_snapshot: bool = False,
    ) -> CoverageFragmentReceipt:
        configured = self.coverage.configuration
        if configured is None or configured.method != "indexed_sampled_residency_edges":
            raise DomainError(
                "ACTION_NOT_CONFIGURED", "Indexed coverage fragments are not configured", 503
            )
        lock_coverage_day_source(db, configured.fingerprint, shared=True)
        CoverageDayRetirementRepository(db).refuse_capture(
            configured.fingerprint, configured.trace.node_id, request.start_at, request.end_at
        )
        config = ProcessingCoverageConfiguration.model_validate(configured.model_dump(mode="json"))
        request = ProcessingCoverageRequest.model_validate(request.model_dump(mode="json"))
        context = UsageTraceConsumeContext.model_validate(context.model_dump(mode="json"))
        deadline = monotonic() + self.coverage.timeout_ms / 1000
        fixed = False
        if fixed_snapshot and db.get_bind().dialect.name == "postgresql":
            if db.scalar(text("SHOW transaction_isolation")) != "repeatable read":
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Fixed fragment requires a repeatable snapshot", 503
                )
            fixed = True
        with transaction_savepoint(db), db.no_autoflush:
            repo = CoverageFragmentRepository(db)
            repo.lock(request.id)
            existing = repo.get(request.id)
            if existing is not None:
                if existing.request != request or existing.fragment.configuration != config:
                    raise DomainError("CONFLICT", "Coverage fragment has different input", 409)
                return CoverageFragmentReceipt(stored=existing, duplicate=True)
            now = self.coverage._now()
            if request.end_at > now:
                raise DomainError("VALIDATION_ERROR", "Coverage window has not ended", 422)
            if (
                request.expected_configuration_fingerprint != config.fingerprint
                or request.ledger.node_id != config.trace.node_id
            ):
                raise DomainError("CONFLICT", "Coverage fragment configuration differs", 409)
            ledger = UsageLedgerRepository(db)
            if fixed:
                # The 1s statement deadline would mask a 1s lock timeout as cancellation.
                # Keep the same exclusive lock, lock order and transaction boundary.
                try:
                    ledger.lock("node", config.trace.node_id, timeout_ms=750)
                except DBAPIError as error:
                    if getattr(error.orig, "sqlstate", None) == "55P03":
                        raise FragmentLedgerBusy() from None
                    raise
                # Match ledger.lock's normal postcondition for all subsequent queries.
                db.execute(text("SET LOCAL lock_timeout = '1s'"))
            else:
                ledger.lock("node", config.trace.node_id)
            if not fixed_snapshot and ledger.head(config.trace.node_id) != request.ledger:
                raise DomainError(
                    "CONFLICT", "Capture requires the current committed ledger head", 409
                )
            view = None
            if fixed_snapshot:
                analysis, view = self.coverage._analysis_and_ledger(db, request, config, now)
            else:
                analysis = self.coverage._analysis(db, request, config, now)
            query = LedgerWindowQuery(
                node_id=config.trace.node_id,
                start_at=request.start_at,
                end_at=request.end_at,
                snapshot=request.ledger,
            )
            # Only reuse the exact all-owner view in the same owned RR transaction.
            # A source analysis can cover fewer edges than the requested fragment;
            # those cases still need the original full-window read.
            if view is None or view.query != query:
                view = LedgerWindowReader(
                    self.sessions,
                    ledger_read_configuration(config.trace.node_id),
                    clock=self.coverage.clock,
                    timeout_ms=self.coverage.timeout_ms,
                ).read_in_transaction(db, query, read_at=now, deadline=deadline)
            fragment = sampled_coverage_fragment(analysis, view)
            cells = apply_method_handoff(
                db,
                config,
                fragment.query,
                fragment.cells,
                request.ledger,
                now,
                sessions=self.sessions,
            )
            if cells != fragment.cells:
                draft_fragment = fragment.model_copy(
                    update={
                        "cells": cells,
                        "identity_revision": self.coverage.identities.revision_in_transaction(db),
                        "recorded_microseconds": sum(
                            c.microseconds for c in cells if c.state == "recorded"
                        ),
                        "unknown_gpu_microseconds": sum(
                            c.microseconds for c in cells if c.state == "unknown"
                        ),
                        "uncovered_gpu_microseconds": sum(
                            c.microseconds for c in cells if c.state == "uncovered"
                        ),
                        "locally_complete": not any(
                            c.state in ("unknown", "uncovered") for c in cells
                        ),
                    }
                )
                fragment = type(fragment).model_validate(
                    {
                        **draft_fragment.model_dump(mode="json"),
                        "fingerprint": draft_fragment.content_fingerprint(),
                    }
                )
            if (
                (not fixed and self.coverage._analysis(db, request, config, now) != analysis)
                or (not fixed_snapshot and ledger.head(config.trace.node_id) != request.ledger)
                or self.coverage.configuration != config
            ):
                raise DomainError(
                    "CONFLICT", "Coverage fragment inputs changed during capture", 409
                )
            draft = StoredCoverageFragment.model_construct(
                request=request,
                fragment=fragment,
                event_id=uuid4(),
                created_at=self.coverage._now(),
                fingerprint="0" * 64,
            )
            stored = StoredCoverageFragment.model_validate(
                {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
            )
            self._append(repo, context, stored)
            db.flush()
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Coverage fragment budget exceeded", 503
                )
            return CoverageFragmentReceipt(stored=stored, duplicate=False)

    @staticmethod
    def _append(
        repo: CoverageFragmentRepository,
        context: UsageTraceConsumeContext,
        value: StoredCoverageFragment,
    ) -> None:
        db, fragment = repo.session, value.fragment
        action = "lyra.usage.coverage_fragment_captured"
        payload = {
            "fragment_id": str(value.request.id),
            "node_id": fragment.query.node_id,
            "fingerprint": value.fingerprint,
            "locally_complete": fragment.locally_complete,
            "quota_usage_available": False,
        }
        db.add(
            DomainEvent(
                event_id=str(value.event_id),
                event_type=action,
                event_version=1,
                aggregate_type="usage_coverage_fragment",
                aggregate_id=str(value.request.id),
                aggregate_version=1,
                occurred_at=value.created_at,
                recorded_at=value.created_at,
                actor=context.actor,
                correlation_id=context.request_id,
                causation_id=str(value.request.id),
                payload=payload,
            )
        )
        db.flush()
        repo.append(value)
        db.add(OutboxEntry(event_id=str(value.event_id), created_at=value.created_at))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=context.actor,
                action=action,
                target=str(value.request.id),
                request_id=context.request_id,
                recorded_at=value.created_at,
                changes=payload,
            )
        )
