"""Report durable source dependencies to a local operator."""

from datetime import UTC, datetime
from itertools import batched
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import Contract, DomainError
from aris.modules.lyra.build_abandonment_service import checked_abandoned_build_in_transaction
from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import completed_coverage_window_id
from aris.modules.lyra.reporting_gap_history_schemas import ReportingGapScanPosition
from aris.modules.lyra.reporting_gap_history_service import (
    covered_reporting_position_in_transaction,
)
from aris.modules.lyra.retained_day_source import (
    RetainedDaySource as RetainedDaySource,
)
from aris.modules.lyra.retained_day_source import (
    daily_archive_freeze as daily_archive_freeze,
)
from aris.modules.lyra.retained_day_source import (
    retained_day_sources_in_transaction,
)
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.stable_replay_floor import stable_replay_floor
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConfiguration, UsageTracePosition
from aris.modules.lyra.trace_progress_reference import TraceProgressReference
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.vega.usage_archive_schemas import UsageArchiveFreeze, UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive

MAX_CONSUMERS = 16
MAX_REVIEWED_BUILDS = 1024
READ_SECONDS = 3


class TraceRetentionDependency(Contract):
    consumer_id: str
    agent_id: str
    node_id: str
    revision: int
    initial_after_seq: int
    processed_through_seq: int
    highest_committed_seq: int
    last_observation_anchor_seq: int | None
    earliest_open_run_seq: int | None
    open_runs: int


class RetentionEvidenceCounts(Contract):
    source_attestations: int
    coverage_build_plans: int
    coverage_build_steps: int
    saved_windows: int
    saved_recorded_weekly_reports: int


class LyraRetentionInventory(Contract):
    read_only: Literal[True] = True
    deletion_enabled: Literal[False] = False
    eligibility: Literal["not_assessed"] = "not_assessed"
    generated_at: AwareDatetime
    consumers: tuple[TraceRetentionDependency, ...] = Field(max_length=MAX_CONSUMERS)
    recording_jobs_by_state: dict[str, int]
    evidence: RetentionEvidenceCounts


class TraceRetentionBoundary(Contract):
    consumer_id: str
    superseded_by: str | None = None
    initial_after_seq: int = Field(default=0, ge=0)
    processed_through_seq: int
    checkpoint_through_seq: int | None
    active_protected_seq: int | None
    checkpoint_protected_seq: int | None
    earliest_protected_seq: int | None

    @property
    def replay_after_seq(self) -> int:
        """Without a sealed checkpoint, replay starts at the configured initial cursor."""
        if self.checkpoint_through_seq is None:
            return self.initial_after_seq
        return self.checkpoint_through_seq


class CoverageBuildDependencies(Contract):
    reviewed_builds: int
    builds_without_saved_windows: int
    truncated: bool
    abandoned_builds: int = 0


def reporting_history_position_in_transaction(
    session: Session, source: UsageArchiveHeadQuery
) -> ReportingGapScanPosition | None:
    return covered_reporting_position_in_transaction(session, source)


def coverage_build_dependencies_in_transaction(
    session: Session, node_id: str
) -> CoverageBuildDependencies:
    """Check whether admitted plans have corresponding immutable interval snapshots."""
    repo = RetentionRepository(session)
    ids = repo.coverage_build_ids(node_id, MAX_REVIEWED_BUILDS + 1)
    selected = ids[:MAX_REVIEWED_BUILDS]
    missing = abandoned = 0
    for batch in batched(selected, 128):
        stopped = BuildLifecycleRepository(session).abandoned_ids(batch)
        for id in stopped:
            plan = CoverageBuildRepository(session).get(id)
            if plan is None or checked_abandoned_build_in_transaction(session, plan) is None:
                raise DomainError("CONFLICT", "Abandoned build inventory differs", 409)
        abandoned += len(stopped)
        expected = tuple(completed_coverage_window_id(id) for id in batch if id not in stopped)
        missing += len(expected) - repo.saved_coverage_build_count(node_id, expected)
    return CoverageBuildDependencies(
        reviewed_builds=len(selected),
        builds_without_saved_windows=missing,
        truncated=len(ids) > len(selected),
        abandoned_builds=abandoned,
    )


def retained_day_archive_boundary_in_transaction(
    session: Session,
    query: UsageWindowQuery,
    snapshot_id: UUID,
    expected_fingerprint: str,
    *,
    include_session_context: bool,
) -> UsageArchiveFreeze | None:
    """Use the stored interval snapshot's fixed reading boundary, without rebuilding it."""
    sources = retained_day_sources_in_transaction(
        session,
        query.node_id,
        {snapshot_id: (query, expected_fingerprint)},
        include_session_context=include_session_context,
    )
    return sources[snapshot_id].freeze if snapshot_id in sources else None


def trace_retention_boundaries_in_transaction(
    session: Session, configuration: UsageTraceConfiguration, before: datetime
) -> tuple[TraceRetentionBoundary, ...]:
    """Summarize all durable consumers of the same source without unprotecting any data."""
    repo = RetentionRepository(session)
    count = repo.cursor_count()
    if count > MAX_CONSUMERS:
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Retention exceeds consumer limit", 503)
    checkpoints = SourcePrefixRepository(session)
    traces = UsageTraceRepository(session)
    from aris.modules.lyra.method_closure_repo import AccountingClosureRepository

    closures = AccountingClosureRepository(session)
    boundaries = []
    positions = repo.positions(count)
    by_consumer = {p.configuration.consumer_id: p for p in positions}
    for position in positions:
        config = position.configuration
        if (config.agent_id, config.node_id) != (configuration.agent_id, configuration.node_id):
            continue
        if config.consumer_id == configuration.consumer_id and config != configuration:
            raise DomainError("CONFLICT", "Retention trace configuration differs", 409)
        closure = closures.get(config.consumer_id)
        if closure is not None:
            closures.require_position(closure, position)
            successor = by_consumer.get(closure.successor.trace.consumer_id)
            if successor is None:
                raise DomainError("CONFLICT", "Sealed accounting successor is missing", 409)
            closures.require_successor_position(closure, successor)
        prefix = checkpoints.eligible(config, before, position.revision)
        active_anchor = _earliest_replay_source(position, session if closure is None else None)
        checkpoint_anchor = None
        checkpoint_seq = None
        if prefix is not None:
            tail = prefix.proofs[-1]
            record = traces.source_reference_at(tail.request.record_id)
            if (
                record is None
                or record.record_fingerprint != tail.request.expected_record_fingerprint
            ):
                raise DomainError("CONFLICT", "Retention checkpoint has no matching trace", 409)
            sealed = record
            if (sealed.configuration, sealed.revision, sealed.after_seq) != (
                config,
                tail.revision,
                tail.last_seq,
            ):
                raise DomainError("CONFLICT", "Retention checkpoint trace differs", 409)
            checkpoint_anchor = _earliest_replay_source(
                sealed, session if closure is None else None
            )
            checkpoint_seq = tail.last_seq
        boundaries.append(
            TraceRetentionBoundary(
                consumer_id=config.consumer_id,
                superseded_by=closure.successor.trace.consumer_id if closure else None,
                initial_after_seq=config.initial_after_seq,
                processed_through_seq=position.after_seq,
                checkpoint_through_seq=checkpoint_seq,
                active_protected_seq=active_anchor,
                checkpoint_protected_seq=checkpoint_anchor,
                earliest_protected_seq=min(
                    (seq for seq in (active_anchor, checkpoint_anchor) if seq is not None),
                    default=None,
                ),
            )
        )
    return tuple(boundaries)


def _earliest_replay_source(
    position: UsageTracePosition | TraceProgressReference, db: Session | None = None
) -> int | None:
    if isinstance(position, TraceProgressReference):
        if db is None or not position.open_run_count:
            return position.earliest_replay_source()
        full = UsageTraceRepository(db).position_at(position.record_id)
        if (
            full is None
            or full.fingerprint != position.record_fingerprint
            or full.configuration != position.configuration
        ):
            raise DomainError("CONFLICT", "Checkpoint position differs from its source", 409)
        position = full
    runs = position.residency.open_runs if position.residency else ()
    anchors = [
        stable_replay_floor(db, position.configuration, run) if db is not None else run.first.seq
        for run in runs
    ]
    if position.trace is not None:
        anchors.append(position.trace.anchor.reference.seq)
    return min(anchors, default=None)


def inspect_retention_dependencies(sessions: sessionmaker[Session]) -> LyraRetentionInventory:
    deadline = monotonic() + READ_SECONDS
    try:
        with sessions() as session, session.no_autoflush:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            elif session.get_bind().dialect.name == "sqlite":
                session.execute(text("BEGIN"))
            transaction_budget(session, 100, 1000, READ_SECONDS * 1000)
            repo = RetentionRepository(session)
            count = repo.cursor_count()
            if count > MAX_CONSUMERS:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Retention inventory exceeds consumer limit", 503
                )
            consumers = []
            archive = VegaUsageArchive(sessions)
            for position in repo.positions(count):
                config = position.configuration
                head = archive.head_in_transaction(
                    session,
                    UsageArchiveHeadQuery(
                        agent_id=config.agent_id,
                        node_id=config.node_id,
                    ),
                )
                if head.highest_committed_seq < position.after_seq:
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE", "Archive is behind the recorded cursor", 503
                    )
                runs = position.residency.open_runs if position.residency else ()
                consumers.append(
                    TraceRetentionDependency(
                        consumer_id=config.consumer_id,
                        agent_id=config.agent_id,
                        node_id=config.node_id,
                        revision=position.revision,
                        initial_after_seq=config.initial_after_seq,
                        processed_through_seq=position.after_seq,
                        highest_committed_seq=head.highest_committed_seq,
                        last_observation_anchor_seq=position.trace.anchor.reference.seq
                        if position.trace
                        else None,
                        earliest_open_run_seq=min((run.first.seq for run in runs), default=None),
                        open_runs=len(runs),
                    )
                )
            result = LyraRetentionInventory(
                generated_at=datetime.now(UTC),
                consumers=tuple(consumers),
                recording_jobs_by_state=repo.jobs_by_state(),
                evidence=RetentionEvidenceCounts.model_validate(repo.evidence_counts()),
            )
            if monotonic() >= deadline:
                raise DomainError("RETRYABLE_DATABASE_ERROR", "Retention inventory timed out", 503)
            return result
    except DBAPIError as error:
        code = database_failure(error)
        raise DomainError(
            code if code == "RETRYABLE_DATABASE_ERROR" else "DEPENDENCY_UNAVAILABLE",
            "Retention inventory is unavailable",
            503,
        ) from None
