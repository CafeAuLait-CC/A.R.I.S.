"""Reuse verified stream steps for exact source exclusion; never reopen their raw packets."""

from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.coverage_day_retirement_repo import (
    CoverageDayRetirementRepository,
    expired_coverage_day,
    lock_coverage_day_source,
)
from aris.modules.lyra.coverage_stream_models import CoverageStreamStepRow
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.source_prefix_schemas import (
    AdvanceSourcePrefix,
    StoredSourcePrefix,
    source_prefix_fingerprint,
)
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext


class StreamSourcePrefixService:
    def __init__(self, streams: CoverageStreamService) -> None:
        self.streams, self.sessions = streams, streams.sessions

    def advance(
        self, context: UsageTraceConsumeContext, stream_id: UUID, request: AdvanceSourcePrefix
    ) -> StoredSourcePrefix:
        request = AdvanceSourcePrefix.model_validate(request.model_dump(mode="json"))
        context = UsageTraceConsumeContext.model_validate(context.model_dump(mode="json"))
        config = self.streams._configuration().trace
        deadline = monotonic() + self.streams.coverage.timeout_ms / 1000
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, self.streams.coverage.timeout_ms)
                lock_coverage_day_source(db, self.streams._configuration().fingerprint, shared=True)
                UsageTraceRepository(db).lock("source_prefix", str(request.id))
                streams = CoverageStreamRepository(db)
                state = streams.get(stream_id)
                if state is None:
                    raise DomainError("NOT_FOUND", "Coverage stream not found", 404)
                if (
                    state.plan.configuration.trace != config
                    or request.expected_configuration_fingerprint != config.fingerprint
                ):
                    raise DomainError("CONFLICT", "Source prefix configuration differs", 409)
                repo = SourcePrefixRepository(db)
                existing = repo.get(request.id)
                if existing is not None:
                    if existing.request != request or existing.configuration != config:
                        raise DomainError(
                            "CONFLICT", "Source prefix operation has different input", 409
                        )
                    if (
                        state.position.source is None
                        or existing.proofs[-1].revision > state.position.source.revision
                    ):
                        raise DomainError(
                            "CONFLICT", "Source prefix exceeds captured progress", 409
                        )
                    return existing
                if CoverageDayRetirementRepository(db).seal(stream_id) is not None:
                    raise expired_coverage_day()
                previous = repo.get(request.previous.id) if request.previous else None
                if request.previous is not None and (
                    previous is None
                    or previous.reference() != request.previous
                    or previous.configuration != config
                ):
                    raise DomainError("CONFLICT", "Previous source prefix differs", 409)
                base = state.plan.request.prefix_checkpoint
                base_revision = base.through_revision if base else 0
                through = request.previous.through_revision if request.previous else 0
                if through < base_revision:
                    raise DomainError("CONFLICT", "Source prefix predates the captured stream", 409)
                after = through - base_revision
                ids = tuple(
                    db.scalars(
                        select(CoverageStreamStepRow.id)
                        .where(
                            CoverageStreamStepRow.stream_id == str(stream_id),
                            CoverageStreamStepRow.revision > after,
                        )
                        .order_by(CoverageStreamStepRow.revision)
                        .limit(request.limit)
                    )
                )
                if not ids:
                    raise DomainError(
                        "SOURCE_PREFIX_CAUGHT_UP", "No further captured source proofs", 409
                    )
                maximum = previous.max_observed_at if previous else None
                proofs = []
                for offset, id in enumerate(ids, 1):
                    step = streams.step(UUID(id))
                    if (
                        step is None
                        or step.before.revision != after + offset - 1
                        or step.source.revision != through + offset
                    ):
                        raise DomainError("CONFLICT", "Captured source chain has a gap", 409)
                    if step.before.max_observed_at != maximum:
                        raise DomainError(
                            "CONFLICT", "Captured source maximum differs from its prefix", 409
                        )
                    maximum = step.max_observed_at
                    proofs.append(step.source)
                    if monotonic() >= deadline:
                        raise DomainError(
                            "RETRYABLE_DATABASE_ERROR", "Captured prefix budget exceeded", 503
                        )
                draft = StoredSourcePrefix.model_construct(
                    request=request,
                    configuration=config,
                    proofs=tuple(proofs),
                    max_observed_at=maximum,
                    event_id=uuid4(),
                    created_at=self.streams.coverage._now(),
                    fingerprint="0" * 64,
                )
                value = StoredSourcePrefix.model_validate(
                    {
                        **draft.model_dump(mode="json"),
                        "fingerprint": source_prefix_fingerprint(draft),
                    }
                )
                action = "lyra.usage.source_prefix_checkpointed"
                payload = {
                    "checkpoint_id": str(request.id),
                    "node_id": config.node_id,
                    "through_revision": value.proofs[-1].revision,
                    "fingerprint": value.fingerprint,
                    "source_deletion_enabled": False,
                }
                db.add(
                    DomainEvent(
                        event_id=str(value.event_id),
                        event_type=action,
                        event_version=1,
                        aggregate_type="usage_source_prefix",
                        aggregate_id=str(request.id),
                        aggregate_version=1,
                        occurred_at=value.created_at,
                        recorded_at=value.created_at,
                        actor=context.actor,
                        correlation_id=context.request_id,
                        causation_id=str(request.previous.id)
                        if request.previous
                        else str(request.id),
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
                        target=str(request.id),
                        request_id=context.request_id,
                        recorded_at=value.created_at,
                        changes=payload,
                    )
                )
                db.flush()
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Captured prefix budget exceeded", 503
                    )
                commit_owned_transaction(db)
                return value
        except DBAPIError as error:
            raise self.streams.coverage._failure(error) from None
