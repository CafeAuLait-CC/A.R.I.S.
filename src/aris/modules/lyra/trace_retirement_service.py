"""Retire bounded old artifacts only after the same week's source and detail exit."""

from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from time import monotonic
from typing import Any
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.acceptance_retirement_models import AcceptanceRetirementWorkRow
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.derivation_retirement_schemas import (
    DerivationRetentionPlan,
)
from aris.modules.lyra.recording_pipeline_repo import RecordingPipelineRepository
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_provenance import capture_trace_provenance
from aris.modules.lyra.trace_recording_pins import recording_needs_trace_in_transaction
from aris.modules.lyra.trace_retirement_models import TraceRetirementWorkRow
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import (
    TraceRetentionPlan,
    TraceRetirement,
    trace_tombstone,
)
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork
from aris.modules.vega.usage_archive_service import VegaUsageArchive


class TraceArtifactMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[TraceRetentionPlan, ...],
        *,
        enabled: bool = False,
        clock: Callable[[], datetime] | None = None,
        wakeup: Callable[[Session, str], None] | None = None,
    ) -> None:
        if not 1 <= len(plans) <= 8 or len({p.plan_id for p in plans}) != len(plans):
            raise ValueError("Trace retention requires explicit distinct reporting plans")
        self.sessions, self.enabled = sessions, enabled
        self.plans = {p.plan_id: TraceRetentionPlan.model_validate(p.model_dump()) for p in plans}
        self.clock = clock or (lambda: datetime.now(UTC))
        self.wakeup = wakeup

    def _now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Trace retention requires an aware clock")
        return value.astimezone(UTC)

    @staticmethod
    def _begin(db: Session) -> None:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        transaction_budget(db, 1000, 2000, 10000)

    def _parent(self, db: Session, id: UUID) -> tuple[WeekRetentionWork, TraceRetentionPlan]:
        # Completed source work is immutable; do not invert the progress-row lock order.
        work = RetentionWorkRepository(db).get(id)
        plan = self.plans.get(work.request.plan_id) if work else None
        if work is None or plan is None:
            raise DomainError("PERMISSION_DENIED", "Trace work is outside this worker", 403)
        if (
            work.state != "completed"
            or work.stage != "done"
            or work.request.definition_fingerprint != plan.definition_fingerprint
            or work.request.source != plan.source
            or work.detail.get("proof_day_index") != 7
        ):
            raise DomainError("CONFLICT", "Original week maintenance is incomplete or differs", 409)
        prior = db.scalar(
            select(AcceptanceRetirementWorkRow).where(
                AcceptanceRetirementWorkRow.work_id == str(id)
            )
        )
        if (
            prior is None
            or prior.state != "completed"
            or prior.scope_fingerprint
            != DerivationRetentionPlan.model_validate(
                plan.model_dump(exclude={"trace"})
            ).fingerprint
        ):
            raise DomainError(
                "CONFLICT", "Original acceptance retirement is incomplete or differs", 409
            )
        return work, plan

    @staticmethod
    def _checked_days(
        db: Session, work: WeekRetentionWork, plan: DerivationRetentionPlan
    ) -> tuple[datetime, datetime]:
        repo = TraceRetirementWorkRepository(db)
        ids = repo.days(work.request.id)
        if not 7 <= len(ids) <= 32:
            raise DomainError("CONFLICT", "Seven retained day sources are required", 409)
        bounds = calendar_boundaries(
            work.request.week, work.request.week + timedelta(days=6), plan.timezone
        )
        found = set()
        for id in ids:
            receipt = DayDetailRepository(db).completed(id)
            header = DayDetailRepository(db).provenance(id)
            if (
                receipt is None
                or header is None
                or receipt.request.work_id != work.request.id
                or receipt.request.expected_report_fingerprint != work.request.report_fingerprint
                or header.source.query != plan.source
                or header.query.node_id != plan.source.node_id
                or header.query.timezone != plan.timezone
                or (header.query.start_at, header.query.end_at)
                not in set(zip(bounds, bounds[1:], strict=False))
            ):
                raise DomainError("CONFLICT", "Retained day sources differ from the old week", 409)
            found.add(header.query.start_at)
        if found != set(bounds[:-1]):
            raise DomainError("CONFLICT", "Retained day sources do not cover all seven dates", 409)
        return bounds[0], bounds[-1]

    def discover(self) -> int:
        if not self.enabled:
            return 0
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            repo = TraceRetirementWorkRepository(db)
            count = 0
            for id in repo.undiscovered(tuple(self.plans)):
                work, plan = self._parent(db, id)
                if repo.get(id) is None:
                    db.add(
                        TraceRetirementWorkRow(
                            work_id=str(work.request.id),
                            scope_fingerprint=plan.fingerprint,
                            state="ready",
                            failures=0,
                            retired_count=0,
                            removed_bytes=0,
                            skipped_count=0,
                            after_revision=None,
                            after_id=None,
                            created_at=now,
                            updated_at=now,
                            available_at=now,
                            reason=None,
                        )
                    )
                    count += 1
            commit_owned_transaction(db)
            return count

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            value = TraceRetirementWorkRepository(db).next_due_at(tuple(self.plans))
            return utc(value) if value else None

    def recent(self) -> tuple[dict[str, Any], ...]:
        if not self.enabled:
            return ()
        with self.sessions() as db:
            return TraceRetirementWorkRepository(db).recent(tuple(self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return TraceRetirementWorkRepository(db).failed_count(tuple(self.plans))

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Trace retirement is paused", 503)
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Maintenance retry requires an aware progress timestamp")
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            row = TraceRetirementWorkRepository(db).get(work_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Trace maintenance not found", 404)
            work, plan = self._parent(db, work_id)
            if (
                row.scope_fingerprint != plan.fingerprint
                or row.state not in {"waiting", "failed"}
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Trace maintenance progress changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = now, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor="system:lyra-maintenance",
                    action="lyra.trace_artifacts.retry_requested",
                    target=plan.source.node_id,
                    request_id="trace-retention-" + str(work_id),
                    recorded_at=now,
                    changes={
                        "work_id": str(work_id),
                        "previous_updated_at": expected_updated_at.isoformat(),
                    },
                )
            )
            if self.wakeup is not None:
                self.wakeup(db, str(work.request.plan_id))
            commit_owned_transaction(db)

    def run_once(self) -> dict[str, object]:
        if not self.enabled:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        now, selected, stamp = self._now(), None, None
        deadline = monotonic() + 8
        try:
            with self.sessions() as db:
                self._begin(db)
                repo = TraceRetirementWorkRepository(db)
                row = repo.next(tuple(self.plans), now)
                if row is None:
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                selected, stamp = (
                    UUID(row.work_id),
                    (
                        utc(row.updated_at),
                        row.retired_count,
                        row.after_id,
                        row.skipped_count,
                    ),
                )
                work, plan = self._parent(db, selected)
                if row.scope_fingerprint != plan.fingerprint:
                    raise DomainError("CONFLICT", "Trace retention scope changed", 409)
                if now < plan.eligible_at(work.request.week):
                    row.state = "waiting"
                    row.available_at = plan.eligible_at(work.request.week)
                    row.reason, row.updated_at = "WAITING_RETENTION_PERIOD", now
                    commit_owned_transaction(db)
                    return {"state": "waiting", "retired": 0, "removed_bytes": 0}
                if row.after_id is None:
                    start, end = self._checked_days(db, work, plan)
                else:
                    # The seven day receipts and completed predecessor are immutable.
                    # Recheck the predecessor above, without rereading every day per batch.
                    bounds = calendar_boundaries(
                        work.request.week, work.request.week + timedelta(days=6), plan.timezone
                    )
                    start, end = bounds[0], bounds[-1]
                archive = VegaUsageArchive(self.sessions, clock=self.clock)
                source_state = archive.retention_state_in_transaction(db, plan.source)
                traces = UsageTraceRepository(db)
                trace_position = traces.position(plan.trace)
                prefix = SourcePrefixRepository(db).eligible(
                    plan.trace, end, trace_position.revision
                )
                if prefix is None:
                    raise DomainError("CONFLICT", "Old trace source prefix is unavailable", 409)
                candidates = repo.candidates(
                    plan.trace.consumer_id,
                    source_state.retired_through_seq,
                    work.updated_at,
                    row.after_revision,
                )
                batch = []
                consumed = 0
                for item in candidates:
                    if consumed + item[2] > 8 * 1024 * 1024:
                        break
                    consumed += item[2]
                    batch.append(item)
                if batch and recording_needs_trace_in_transaction(
                    db, tuple(item[0] for item in batch), deadline=deadline
                ):
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE",
                        "Unfinished recording still needs an old trace",
                        503,
                    )
                streams = RetentionRepository(db).pending_coverage_stream_ids(
                    plan.source.node_id, 65
                )
                if len(streams) > 64:
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE", "Trace dependencies exceed the stream budget", 503
                    )
                through_revision = trace_position.revision - 2
                for stream_id in streams:
                    stream = CoverageStreamRepository(db).get(stream_id)
                    if stream is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Coverage stream disappeared", 503
                        )
                    if stream.plan.configuration.trace.consumer_id != plan.trace.consumer_id:
                        continue
                    if stream.plan.configuration.trace != plan.trace:
                        raise DomainError("CONFLICT", "Pending stream trace scope differs", 409)
                    through_revision = min(
                        through_revision,
                        stream.position.source.revision if stream.position.source else 0,
                    )
                if any(revision > through_revision for _, revision, _ in batch):
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE",
                        "An unfinished coverage stream still needs old sources",
                        503,
                    )
                retiring = []
                count = removed = 0
                for id, revision, length in batch:
                    traces.lock("operation", str(id))
                    full = traces.get(id)
                    if full is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Original trace disappeared", 503
                        )
                    p = capture_trace_provenance(full)
                    if (
                        p.position.configuration != plan.trace
                        or p.position.revision != revision
                        or p.position.recorded_at is None
                        or p.position.recorded_at > work.updated_at
                    ):
                        raise DomainError("CONFLICT", "Old trace source binding differs", 409)
                    batch_binding = RecordingPipelineRepository(db).get(id, mode="stable")
                    if (
                        batch_binding is None
                        or batch_binding.request.source != full.request
                        or batch_binding.configuration.trace != plan.trace
                        or {(run.id, run.intervals, run.state) for run in p.runs}
                        != {
                            (run.run_id, run.observed_intervals, run.state_at_record)
                            for run in batch_binding.outcomes
                        }
                    ):
                        raise DomainError("CONFLICT", "Old trace pipeline binding differs", 409)
                    row.after_revision, row.after_id = revision, str(id)
                    if (
                        not start
                        <= p.first_source_at
                        <= p.last_source_at
                        < end - timedelta(seconds=60)
                        or p.position.revision > prefix.proofs[-1].revision
                    ):
                        row.skipped_count += 1
                        continue
                    values: dict[str, Any] = dict(
                        work_id=selected,
                        work_fingerprint=work.request.fingerprint,
                        plan=plan,
                        week=work.request.week,
                        provenance=p,
                        source_retired_through_seq=source_state.retired_through_seq,
                        prefix=prefix.reference(),
                        retired_at=now,
                        original_canonical_bytes=length,
                    )
                    unchecked = TraceRetirement.model_construct(**values, fingerprint="0" * 64)
                    value = TraceRetirement(**values, fingerprint=unchecked.content_fingerprint())
                    saving = (
                        length
                        - len(trace_tombstone(value).encode())
                        - len(canonical_trace(value).encode())
                    )
                    if saving <= 0:
                        row.skipped_count += 1
                        continue
                    retiring.append(value)
                    count += 1
                    removed += saving
                if retiring:
                    TraceRetirementRepository(db).append_many(tuple(retiring))
                row.retired_count += count
                row.removed_bytes += removed
                deferred = not candidates and repo.awaiting_source_retirement(
                    plan.trace.consumer_id,
                    source_state.retired_through_seq,
                    start,
                    min(end - timedelta(seconds=60), work.updated_at),
                    row.after_revision,
                )
                row.failures, row.reason, row.updated_at = 0, None, now
                row.state = "ready" if candidates else "waiting" if deferred else "completed"
                row.available_at = now if candidates else None
                if deferred:
                    local = now.astimezone(ZoneInfo(plan.timezone))
                    next_week = local.date() + timedelta(days=7 - local.weekday())
                    row.available_at = datetime.combine(next_week, time(0, 5), local.tzinfo)
                    row.reason = "WAITING_SOURCE_RETIREMENT"
                    commit_owned_transaction(db)
                    return {
                        "state": row.state,
                        "retired": 0,
                        "removed_bytes": 0,
                        "reason": row.reason,
                    }
                db.add(
                    AuditEntry(
                        id=str(
                            uuid5(
                                selected,
                                "trace-batch/"
                                + str(row.after_id)
                                + ("/done" if not candidates else ""),
                            )
                        ),
                        actor="system:lyra-maintenance",
                        action="lyra.trace_artifacts.retired",
                        target=plan.source.node_id,
                        request_id="trace-retention-" + str(selected),
                        recorded_at=now,
                        changes={
                            "work_id": str(selected),
                            "retired": count,
                            "removed_bytes": removed,
                            "completed": row.state == "completed",
                            "waiting_source_retirement": deferred,
                        },
                    )
                )
                commit_owned_transaction(db)
                return {
                    "state": row.state,
                    "retired": count,
                    "removed_bytes": removed,
                    "reason": row.reason,
                }
        except (DomainError, DBAPIError) as error:
            reason = error.code if isinstance(error, DomainError) else database_failure(error)
            if selected is None or stamp is None:
                raise DomainError(reason, "Trace maintenance is unavailable", 503) from None
            with self.sessions() as db:
                self._begin(db)
                current = TraceRetirementWorkRepository(db).get(selected)
                if (
                    current is not None
                    and (
                        utc(current.updated_at),
                        current.retired_count,
                        current.after_id,
                        current.skipped_count,
                    )
                    == stamp
                ):
                    current.failures += 1
                    current.state = (
                        "waiting"
                        if current.failures < 3
                        and reason in {"DEPENDENCY_UNAVAILABLE", "RETRYABLE_DATABASE_ERROR"}
                        else "failed"
                    )
                    current.reason, current.updated_at = reason, now
                    current.available_at = (
                        now + timedelta(seconds=60 * 2 ** (current.failures - 1))
                        if current.state == "waiting"
                        else None
                    )
                    commit_owned_transaction(db)
                    return {
                        "state": current.state,
                        "reason": reason,
                        "retired": 0,
                        "removed_bytes": 0,
                    }
            return {"state": "lost_claim", "retired": 0, "removed_bytes": 0}
