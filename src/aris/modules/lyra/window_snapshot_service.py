"""Capture consistent historical metrics and read saved results under current permissions."""

from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.history_service import NodeUserHistoryService
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra import window_source_verification
from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import CreateUnrecordedCoverageBuild
from aris.modules.lyra.coverage_ledger import indexed_coverage_ledger
from aris.modules.lyra.coverage_ledger_service import CoverageLedgerReader
from aris.modules.lyra.coverage_schemas import (
    ProcessingCoverageConfiguration,
    StoredProcessingCoverage,
)
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_segment_decode import segment_decoding_scope
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery
from aris.modules.lyra.method_handoff import apply_method_handoff
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext
from aris.modules.lyra.unrecorded_window import is_unrecorded_window
from aris.modules.lyra.window_coverage import SAMPLED_IDLE, sampled_usage_window
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_reader_schemas import SavedWindowView
from aris.modules.lyra.window_schemas import SampledUsageWindow, usage_window_fingerprint
from aris.modules.lyra.window_snapshot_inputs import (
    committed_build_manifests,
    selected_window_manifests,
    window_identities,
)
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import (
    CaptureUsageWindow,
    StoredUsageWindow,
    UsageWindowReceipt,
    window_snapshot_fingerprint,
)
from aris.modules.vega.usage_archive_schemas import UsageArchiveHead, UsageArchiveHeadQuery


class WindowArchiveReader(Protocol):
    def head_in_transaction(
        self, session: Session, query: UsageArchiveHeadQuery
    ) -> UsageArchiveHead: ...


class UsageWindowSnapshotService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        coverage: ProcessingCoverageService,
        archive: WindowArchiveReader,
        identities: NodeUserHistoryService,
        *,
        configuration: ProcessingCoverageConfiguration | None = None,
        clock: Callable[[], datetime] | None = None,
        timeout_ms: int = 300000,
    ) -> None:
        if type(timeout_ms) is not int or not 1000 <= timeout_ms <= 300000:
            raise ValueError("window snapshot creation requires an internal bounded timeout")
        self.sessions, self.coverage, self.archive, self.identities = (
            sessions,
            coverage,
            archive,
            identities,
        )
        self.configuration, self.timeout_ms = configuration, timeout_ms
        self.clock = clock or (lambda: datetime.now(UTC))
        self.reader = UsageWindowReader(sessions, timeout_ms=min(timeout_ms, 10000))

    def _now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("window snapshot clock requires a timezone")
        return value.astimezone(UTC)

    def _begin(self, session: Session, *, read_only: bool = False) -> None:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            session.execute(
                text(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                    + (", READ ONLY" if read_only else "")
                )
            )
        elif dialect == "sqlite":
            session.execute(text("BEGIN"))
        else:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Unsupported snapshot database", 503)
        transaction_budget(session, 100, 1000, self.timeout_ms)

    @staticmethod
    def _failure(error: DBAPIError) -> DomainError:
        code = database_failure(error)
        # REPEATABLE READ can observe absence before an identical creator commits.
        diag = getattr(error.orig, "diag", None)
        if (
            getattr(error.orig, "sqlstate", None) == "23505"
            and getattr(diag, "constraint_name", None) == "usage_window_snapshots_pkey"
        ):
            code = "RETRYABLE_DATABASE_ERROR"
        return DomainError(
            code if code == "RETRYABLE_DATABASE_ERROR" else "DEPENDENCY_UNAVAILABLE",
            "Window snapshot database is unavailable",
            503,
        )

    @staticmethod
    def _deadline(deadline: float) -> None:
        if monotonic() >= deadline:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Window snapshot budget exceeded", 503)

    def _build(
        self,
        session: Session,
        request: CaptureUsageWindow,
        config: ProcessingCoverageConfiguration,
        source: UsageArchiveHead,
        revision: int | None,
        read_at: datetime,
        deadline: float,
        *,
        committed: tuple[StoredProcessingCoverage, ...] | None = None,
        sampled_boundaries: bool = True,
    ) -> SampledUsageWindow:
        with segment_decoding_scope(session):
            return self._build_in_scope(
                session,
                request,
                config,
                source,
                revision,
                read_at,
                deadline,
                committed=committed,
                sampled_boundaries=sampled_boundaries,
            )

    def _build_in_scope(
        self,
        session: Session,
        request: CaptureUsageWindow,
        config: ProcessingCoverageConfiguration,
        source: UsageArchiveHead,
        revision: int | None,
        read_at: datetime,
        deadline: float,
        *,
        sampled_boundaries: bool,
        committed: tuple[StoredProcessingCoverage, ...] | None = None,
    ) -> SampledUsageWindow:
        if request.prefix_checkpoint is not None:
            SourcePrefixRepository(session).checked(
                request.prefix_checkpoint,
                config.trace,
                request.query.start_at,
            )
        if committed is None:
            UsageWindowRepository(session).check_manifest_bytes(request.manifests)
            manifests = selected_window_manifests(
                session, self.coverage, request.manifests, deadline
            )
        else:
            manifests = committed
        ledger_context = None
        if config.method == "indexed_sampled_residency_edges":
            reader = CoverageLedgerReader(
                self.sessions,
                config.trace.node_id,
                clock=self.clock,
                timeout_ms=min(self.timeout_ms, 10000),
            )
            view = reader.reader.read_in_transaction(
                session,
                LedgerWindowQuery(
                    node_id=request.ledger.node_id,
                    start_at=request.query.start_at,
                    end_at=request.query.end_at,
                    snapshot=request.ledger,
                ),
                read_at=read_at,
                deadline=deadline,
            )
            ledger_context = reader.dependencies(
                session,
                indexed_coverage_ledger(view),
                view,
                tuple(value.analysis.request.ledger for value in manifests),
                deadline=deadline,
            )
        ClosedLedgerRepository(session).require_retained(
            request.query.node_id, request.query.start_at
        )
        entries = (
            ()
            if ledger_context is not None
            else UsageLedgerRepository(session).prefix(request.ledger)
        )
        identities = window_identities(
            session, self.identities, manifests, revision, read_at, deadline
        )
        result = sampled_usage_window(
            request.query,
            config,
            source,
            request.ledger,
            entries,
            manifests,
            identities,
            identity_revision=revision,
            read_at=read_at,
            prefix_checkpoint=request.prefix_checkpoint,
            ledger_context=ledger_context,
            ledger_anchor=UsageLedgerRepository(session).retained_anchor(request.query.node_id),
            sampled_boundaries=sampled_boundaries,
        )
        cells = apply_method_handoff(
            session,
            config,
            request.query,
            result.cells,
            request.ledger,
            read_at,
            sessions=self.sessions,
        )
        if cells != result.cells:
            known = sum(c.microseconds for c in cells if c.state in ("recorded", "observed_idle"))
            unknown = sum(c.microseconds for c in cells if c.state == "unknown")
            uncovered = sum(c.microseconds for c in cells if c.state == "uncovered")
            verified = sum(
                c.microseconds
                for c in cells
                if c.state == "recorded"
                and (
                    request.query.owner_id is None or request.query.owner_id in c.credited_owner_ids
                )
            )
            complete = result.source_prefix_complete and unknown == uncovered == 0
            draft_result = result.model_copy(
                update={
                    "cells": cells,
                    "covered_gpu_microseconds": known,
                    "unknown_gpu_microseconds": unknown,
                    "uncovered_gpu_microseconds": uncovered,
                    "verified_usage_microseconds": verified,
                    "coverage": "complete" if complete else "partial" if known else "unknown",
                    "quota_usage_available": complete,
                    "total_usage_microseconds": verified if complete else None,
                }
            )
            result = SampledUsageWindow.model_validate(
                {
                    **draft_result.model_dump(mode="json"),
                    "fingerprint": usage_window_fingerprint(draft_result),
                }
            )
        self._deadline(deadline)
        return result

    def capture(
        self, context: UsageTraceConsumeContext, request: CaptureUsageWindow
    ) -> UsageWindowReceipt:
        if self.configuration is None:
            raise DomainError("USAGE_NOT_CONFIGURED", "Window snapshot capture is not enabled", 503)
        config = ProcessingCoverageConfiguration.model_validate(
            self.configuration.model_dump(mode="json")
        )
        context = UsageTraceConsumeContext.model_validate(context.model_dump(mode="json"))
        request = CaptureUsageWindow.model_validate(request.model_dump(mode="json"))
        if request.expected_configuration_fingerprint != config.fingerprint:
            raise DomainError("CONFLICT", "Window capture configuration differs", 409)
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            with self.sessions() as session:
                self._begin(session)
                repo = UsageWindowRepository(session)
                prior = repo.get(request.id)
                if prior is not None:
                    if prior.request != request or prior.window.configuration != config:
                        raise DomainError("CONFLICT", "Window operation has different input", 409)
                    return UsageWindowReceipt(snapshot=prior, duplicate=True)
                source = self.archive.head_in_transaction(
                    session,
                    UsageArchiveHeadQuery(
                        agent_id=config.trace.agent_id, node_id=config.trace.node_id
                    ),
                )
                if (
                    source.fingerprint != request.expected_source_fingerprint
                    or UsageLedgerRepository(session).head(config.trace.node_id) != request.ledger
                ):
                    raise DomainError(
                        "CONFLICT", "Window capture committed boundaries changed", 409
                    )
                revision = self.identities.revision_in_transaction(session)
                read_at = self._now()
                if request.query.end_at > read_at:
                    raise DomainError("VALIDATION_ERROR", "Window capture has not ended", 422)
                result = self._build(session, request, config, source, revision, read_at, deadline)
                draft = StoredUsageWindow.model_construct(
                    request=request,
                    window=result,
                    event_id=uuid4(),
                    created_at=self._now(),
                    fingerprint="0" * 64,
                )
                stored = StoredUsageWindow.model_validate(
                    {
                        **draft.model_dump(mode="json"),
                        "fingerprint": window_snapshot_fingerprint(draft),
                    }
                )
                self._append(repo, context, stored)
                session.flush()
                self._deadline(deadline)
                commit_owned_transaction(session)
                return UsageWindowReceipt(snapshot=stored, duplicate=False)
        except DBAPIError as error:
            raise self._failure(error) from None

    def capture_build_in_transaction(
        self,
        session: Session,
        context: UsageTraceConsumeContext,
        plan_id: UUID,
    ) -> UsageWindowReceipt:
        """Finish the existing admitted build; arbitrary historical heads are not accepted."""
        plans = CoverageBuildRepository(session)
        plans.lock(plan_id)
        BuildLifecycleRepository(session).require_active(plan_id, locked=True)
        plan = plans.get(plan_id)
        if plan is None:
            raise DomainError("NOT_FOUND", "Coverage build not found", 404)
        repo = UsageWindowRepository(session)
        prior = repo.get(plan.window_id)
        if prior is not None:
            if (
                prior.request.query != plan.request.query
                or prior.window.configuration != plan.configuration
                or prior.window.source != plan.source
                or prior.request.ledger != plan.request.ledger
                or prior.window.identity_revision != plan.identity_revision
                or prior.request.prefix_checkpoint != plan.request.prefix_checkpoint
            ):
                raise DomainError("CONFLICT", "Coverage build window differs", 409)
            return UsageWindowReceipt(snapshot=prior, duplicate=True)
        if self.configuration != plan.configuration:
            raise DomainError("USAGE_NOT_CONFIGURED", "Coverage build configuration is paused", 503)
        deadline = monotonic() + self.timeout_ms / 1000
        steps = plans.completed_steps(plan)
        request = CaptureUsageWindow(
            id=plan.window_id,
            prefix_checkpoint=plan.request.prefix_checkpoint,
            query=plan.request.query,
            expected_configuration_fingerprint=plan.configuration.fingerprint,
            expected_source_fingerprint=plan.source.fingerprint,
            ledger=plan.request.ledger,
            manifests=tuple(step.manifest for step in steps),
        )
        repo.check_manifest_bytes(request.manifests)
        committed = committed_build_manifests(session, plan, steps, deadline)
        read_at = self._now()
        result = self._build(
            session,
            request,
            plan.configuration,
            plan.source,
            plan.identity_revision,
            read_at,
            deadline,
            committed=committed,
        )
        if isinstance(plan.request, CreateUnrecordedCoverageBuild):
            if not is_unrecorded_window(result):
                raise DomainError(
                    "CONFLICT", "Unrecorded build contains positive usage evidence", 409
                )
        elif not result.source_prefix_complete:
            raise DomainError("CONFLICT", "Coverage build source prefix is incomplete", 409)
        draft = StoredUsageWindow.model_construct(
            request=request,
            window=result,
            event_id=uuid4(),
            created_at=self._now(),
            fingerprint="0" * 64,
        )
        stored = StoredUsageWindow.model_validate(
            {
                **draft.model_dump(mode="json"),
                "fingerprint": window_snapshot_fingerprint(draft),
            }
        )
        self._append(repo, context, stored)
        session.flush()
        self._deadline(deadline)
        return UsageWindowReceipt(snapshot=stored, duplicate=False)

    def exact(self, id: UUID) -> StoredUsageWindow:
        """Internal historical receipt. User-facing reads must call read()."""
        try:
            with self.sessions() as session, session.no_autoflush:
                transaction_budget(session, 100, 1000, 10000)
                result = UsageWindowRepository(session).get(id)
                if result is None:
                    raise DomainError("NOT_FOUND", "Window snapshot not found", 404)
                return result
        except DBAPIError as error:
            raise self._failure(error) from None

    def read(self, actor: ActorContext, id: UUID) -> SavedWindowView:
        return self.reader.read(actor, id)

    def reverify(self, id: UUID) -> StoredUsageWindow:
        deadline = monotonic() + self.timeout_ms / 1000
        try:
            with self.sessions() as session, session.no_autoflush, ExitStack() as reads:
                self._begin(session, read_only=True)
                reads.enter_context(self.coverage.identities.snapshot_read_scope(session))
                result = UsageWindowRepository(session).get(id)
                if result is None:
                    raise DomainError("NOT_FOUND", "Window snapshot not found", 404)
                if result.consolidation is not None:
                    from aris.modules.lyra.consolidated_day_service import ConsolidatedDayService

                    ConsolidatedDayService(self).reverify_in_transaction(
                        session, result, deadline=deadline
                    )
                    return result
                if BuildSealRepository(session).for_snapshot(id) is not None:
                    raise DomainError(
                        "COVERAGE_PROOFS_EXPIRED",
                        "Working proof retention is finalized; read the saved report",
                        410,
                    )
                if (
                    UsageLedgerRepository(session).head(result.request.query.node_id).revision
                    < result.request.ledger.revision
                ):
                    raise DomainError(
                        "CONFLICT", "Window ledger prefix is no longer available", 409
                    )
                committed = None
                if (
                    session.get_bind().dialect.name == "postgresql"
                    and len(result.request.manifests)
                    >= window_source_verification.PARALLEL_MANIFEST_THRESHOLD
                ):
                    committed = window_source_verification.parallel_window_manifests(
                        session, self.sessions, self.coverage, result.request.manifests, deadline
                    )
                window = self._build(
                    session,
                    result.request,
                    result.window.configuration,
                    result.window.source,
                    result.window.identity_revision,
                    result.window.read_at,
                    deadline,
                    committed=committed,
                    # A window with no sampled-idle cell is identical under either rule.
                    sampled_boundaries=any(
                        cell.reason == SAMPLED_IDLE for cell in result.window.cells
                    ),
                )
                if window != result.window:
                    raise DomainError("CONFLICT", "Captured window evidence changed", 409)
                return result
        except DBAPIError as error:
            raise self._failure(error) from None

    def reverify_unrecorded(self, id: UUID) -> StoredUsageWindow:
        """Validate the configured lack of coverage, without claiming original raw replay."""
        try:
            with self.sessions() as db:
                self._begin(db, read_only=True)
                result = UsageWindowRepository(db).get(id)
                if result is None:
                    raise DomainError("NOT_FOUND", "Window snapshot not found", 404)
                if not is_unrecorded_window(result.window):
                    raise DomainError("CONFLICT", "Window is not wholly before recording", 409)
                return result
        except DBAPIError as error:
            raise self._failure(error) from None

    @staticmethod
    def _append(
        repo: UsageWindowRepository, context: UsageTraceConsumeContext, value: StoredUsageWindow
    ) -> None:
        session, action = repo.session, "lyra.usage.window_captured"
        payload = {
            "snapshot_id": str(value.request.id),
            "node_id": value.request.query.node_id,
            "fingerprint": value.fingerprint,
            "coverage": value.window.coverage,
            "ledger_revision": value.window.ledger.revision,
            "source_ceiling": value.window.source.highest_committed_seq,
        }
        session.add(
            DomainEvent(
                event_id=str(value.event_id),
                event_type=action,
                event_version=1,
                aggregate_type="usage_window_snapshot",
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
        session.flush()
        repo.append(value)
        session.add(OutboxEntry(event_id=str(value.event_id), created_at=value.created_at))
        session.add(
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
