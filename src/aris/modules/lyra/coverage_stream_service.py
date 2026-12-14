"""One bounded, restartable source step; idle work has no timer or database loop."""

from datetime import datetime
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction, transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.coverage_day_retirement_repo import (
    CoverageDayRetirementRepository,
    expired_coverage_day,
    lock_coverage_day_source,
)
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.coverage_schemas import (
    ProcessingCoverageConfiguration,
    ProcessingCoverageRequest,
)
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import (
    AdvanceCoverageStream,
    CoverageStreamAdvanceResult,
    CoverageStreamState,
    CreateCoverageStream,
    StoredCoverageStream,
    StoredCoverageStreamStep,
    StreamFragmentReference,
    initial_stream_position,
    stream_fingerprint,
)
from aris.modules.lyra.coverage_stream_sources import stream_source_floor
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.retention_capture_service import protect_pending_recording_in_transaction
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext
from aris.modules.vega.archive_guard_service import protect_archive_sources_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class CoverageStreamService:
    def __init__(self, fragments: CoverageFragmentService) -> None:
        self.fragments, self.coverage, self.sessions = (
            fragments,
            fragments.coverage,
            fragments.sessions,
        )

    def _configuration(self) -> ProcessingCoverageConfiguration:
        config = self.coverage.configuration
        if config is None or config.method != "indexed_sampled_residency_edges":
            raise DomainError(
                "ACTION_NOT_CONFIGURED", "Incremental coverage is not configured", 503
            )
        return ProcessingCoverageConfiguration.model_validate(config.model_dump(mode="json"))

    def exact(self, id: UUID) -> CoverageStreamState:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.coverage.timeout_ms)
                state = CoverageStreamRepository(db).get(id)
                if state is None:
                    raise DomainError("NOT_FOUND", "Coverage stream not found", 404)
                return state
        except DBAPIError as error:
            raise self.coverage._failure(error) from None

    def create(
        self, context: UsageTraceConsumeContext, request: CreateCoverageStream
    ) -> CoverageStreamState:
        config = self._configuration()
        context = UsageTraceConsumeContext.model_validate(context.model_dump(mode="json"))
        request = CreateCoverageStream.model_validate(request.model_dump(mode="json"))
        if (
            request.expected_configuration_fingerprint != config.fingerprint
            or request.query.node_id != config.trace.node_id
        ):
            raise DomainError("CONFLICT", "Coverage stream configuration differs", 409)
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.coverage.timeout_ms)
                repo = CoverageStreamRepository(db)
                lock_coverage_day_source(db, config.fingerprint, shared=True)
                repo.lock(request.id)
                if CoverageDayRetirementRepository(db).seal(request.id) is not None:
                    raise expired_coverage_day()
                prior = repo.get(request.id)
                if prior is not None:
                    if prior.plan.request != request or prior.plan.configuration != config:
                        raise DomainError("CONFLICT", "Coverage stream has different input", 409)
                    return prior
                AccountingClosureRepository(db).require_active(config.trace.consumer_id)
                if request.prefix_checkpoint is not None:
                    SourcePrefixRepository(db).checked(
                        request.prefix_checkpoint, config.trace, request.query.start_at
                    )
                    if (
                        request.prefix_checkpoint.through_revision
                        > UsageTraceRepository(db).position(config.trace).revision
                    ):
                        raise DomainError("CONFLICT", "Source prefix is not committed", 409)
                now = self.coverage._now()
                if request.query.start_at > now:
                    raise DomainError("VALIDATION_ERROR", "Coverage stream has not started", 422)
                draft = StoredCoverageStream.model_construct(
                    request=request,
                    configuration=config,
                    event_id=uuid4(),
                    created_at=now,
                    fingerprint="0" * 64,
                )
                plan = StoredCoverageStream.model_validate(
                    {
                        **draft.model_dump(mode="json"),
                        "fingerprint": stream_fingerprint("coverage_stream", draft),
                    }
                )
                floor = stream_source_floor(db, config.trace, initial_stream_position(plan).source)
                protect_archive_sources_in_transaction(
                    db,
                    UsageArchiveHeadQuery(
                        agent_id=config.trace.agent_id, node_id=config.trace.node_id
                    ),
                    after_seq=floor - 1,
                )
                protect_pending_recording_in_transaction(db)
                self._event(
                    db,
                    context,
                    plan.event_id,
                    request.id,
                    "lyra.usage.coverage_stream_created",
                    plan.created_at,
                    {
                        "stream_id": str(request.id),
                        "node_id": config.trace.node_id,
                        "fingerprint": plan.fingerprint,
                        "quota_usage_available": False,
                    },
                )
                repo.append_plan(plan)
                db.flush()
                state = repo.get(request.id)
                assert state is not None
                commit_owned_transaction(db)
                return state
        except DBAPIError as error:
            raise self.coverage._failure(error) from None

    def advance(
        self, context: UsageTraceConsumeContext, request: AdvanceCoverageStream
    ) -> CoverageStreamAdvanceResult:
        config = self._configuration()
        context = UsageTraceConsumeContext.model_validate(context.model_dump(mode="json"))
        request = AdvanceCoverageStream.model_validate(request.model_dump(mode="json"))
        deadline = monotonic() + self.coverage.timeout_ms / 1000
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.coverage.timeout_ms)
                with transaction_savepoint(db), db.no_autoflush:
                    repo = CoverageStreamRepository(db)
                    lock_coverage_day_source(db, config.fingerprint, shared=True)
                    repo.lock(request.stream_id)
                    if CoverageDayRetirementRepository(db).seal(request.stream_id) is not None:
                        raise expired_coverage_day()
                    state = repo.get(request.stream_id)
                    if state is None:
                        raise DomainError("NOT_FOUND", "Coverage stream not found", 404)
                    plan, before = state.plan, state.position
                    if (
                        plan.configuration != config
                        or plan.fingerprint != request.expected_stream_fingerprint
                    ):
                        raise DomainError("CONFLICT", "Coverage stream configuration changed", 409)
                    duplicate = repo.step(request.id)
                    if duplicate is not None:
                        if duplicate.request != request:
                            raise DomainError(
                                "CONFLICT", "Coverage stream step has different input", 409
                            )
                        return CoverageStreamAdvanceResult(
                            state=CoverageStreamState(plan=plan, position=duplicate.position()),
                            step=duplicate,
                            status="duplicate",
                        )
                    AccountingClosureRepository(db).require_active(config.trace.consumer_id)
                    if (before.revision, before.fingerprint) != (
                        request.expected_revision,
                        request.expected_position_fingerprint,
                    ):
                        raise DomainError(
                            "CONFLICT", "Coverage stream advanced; refresh its progress", 409
                        )
                    if before.covered_until == plan.request.query.end_at:
                        return CoverageStreamAdvanceResult(
                            state=state, step=None, status="window_reached"
                        )
                    revision = before.source.revision if before.source else 0
                    after = (
                        before.source.last_seq if before.source else config.trace.initial_after_seq
                    )
                    protect_archive_sources_in_transaction(
                        db,
                        UsageArchiveHeadQuery(
                            agent_id=config.trace.agent_id, node_id=config.trace.node_id
                        ),
                        after_seq=stream_source_floor(db, config.trace, before.source) - 1,
                    )
                    protect_pending_recording_in_transaction(db)
                    proof = TraceAttestationRepository(db).at_revision(
                        config.trace.consumer_id, revision + 1
                    )
                    if proof is None:
                        return CoverageStreamAdvanceResult(
                            state=state, step=None, status="waiting_source"
                        )
                    if (
                        proof.configuration_fingerprint != config.trace.fingerprint
                        or proof.first_seq != after + 1
                    ):
                        raise DomainError("CONFLICT", "Coverage source sequence changed", 409)
                    record = UsageTraceRepository(db).get(proof.request.record_id)
                    if record is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Coverage source record is unavailable", 503
                        )
                    now = self.coverage._now()
                    until = before.covered_until
                    if record.after_trace is not None:
                        until = max(
                            until,
                            min(
                                record.after_trace.anchor.reference.compute_observed_at,
                                plan.request.query.end_at,
                                now,
                            ),
                        )
                    fragment = None
                    if until > before.covered_until:
                        head = UsageLedgerRepository(db).head(config.trace.node_id)
                        capture = ProcessingCoverageRequest(
                            id=request.id,
                            attestation_id=proof.request.id,
                            expected_attestation_fingerprint=proof.fingerprint,
                            expected_configuration_fingerprint=config.fingerprint,
                            start_at=before.covered_until,
                            end_at=until,
                            ledger=head,
                        )
                        receipt = self.fragments.record_in_transaction(db, context, capture)
                        fragment = StreamFragmentReference.of(receipt.stored)
                    else:
                        verified, _ = self.coverage.attestations.reverify_sources_in_transaction(
                            db, proof.request.id
                        )
                        if verified != proof:
                            raise DomainError("CONFLICT", "Coverage source proof changed", 409)
                    high = (
                        record.before.trace.anchor.reference.compute_observed_at
                        if record.before.trace
                        else None
                    )
                    rebuild = before.requires_rebuild
                    for source in record.sources:
                        if source.observation is not None:
                            time = source.observation.reference.compute_observed_at
                            if high is not None and time < high:
                                rebuild = True
                            high = max(high, time) if high is not None else time
                    if record.after_trace is not None and record.after_trace.blocked_at is not None:
                        rebuild = True
                    times = [
                        source.observation.reference.compute_observed_at
                        for source in record.sources
                        if source.observation is not None
                    ]
                    if record.before.trace is not None:
                        times.append(record.before.trace.anchor.reference.compute_observed_at)
                    if before.max_observed_at is not None:
                        times.append(before.max_observed_at)
                    draft = StoredCoverageStreamStep.model_construct(
                        request=request,
                        before=before,
                        source=proof,
                        fragment=fragment,
                        covered_until=until,
                        max_observed_at=max(times) if times else None,
                        requires_rebuild=rebuild,
                        event_id=uuid4(),
                        created_at=self.coverage._now(),
                        fingerprint="0" * 64,
                    )
                    step = StoredCoverageStreamStep.model_validate(
                        {
                            **draft.model_dump(mode="json"),
                            "fingerprint": stream_fingerprint("coverage_stream_step", draft),
                        }
                    )
                    self._event(
                        db,
                        context,
                        step.event_id,
                        request.id,
                        "lyra.usage.coverage_stream_advanced",
                        step.created_at,
                        {
                            "stream_id": str(plan.request.id),
                            "revision": step.before.revision + 1,
                            "fingerprint": step.fingerprint,
                            "quota_usage_available": False,
                        },
                    )
                    repo.append_step(step)
                    db.flush()
                    saved = repo.get(plan.request.id)
                    assert saved is not None
                    if monotonic() >= deadline:
                        raise DomainError(
                            "RETRYABLE_DATABASE_ERROR", "Coverage stream step budget exceeded", 503
                        )
                    result = CoverageStreamAdvanceResult(state=saved, step=step, status="advanced")
                commit_owned_transaction(db)
                return result
        except DBAPIError as error:
            raise self.coverage._failure(error) from None

    @staticmethod
    def _event(
        db: Session,
        context: UsageTraceConsumeContext,
        event_id: UUID,
        target: UUID,
        action: str,
        at: datetime,
        payload: dict[str, object],
    ) -> None:
        db.add(
            DomainEvent(
                event_id=str(event_id),
                event_type=action,
                event_version=1,
                aggregate_type="usage_coverage_stream",
                aggregate_id=str(target),
                aggregate_version=1,
                occurred_at=at,
                recorded_at=at,
                actor=context.actor,
                correlation_id=context.request_id,
                causation_id=str(target),
                payload=payload,
            )
        )
        db.flush()
        db.add(OutboxEntry(event_id=str(event_id), created_at=at))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=context.actor,
                action=action,
                target=str(target),
                request_id=context.request_id,
                recorded_at=at,
                changes=payload,
            )
        )
