"""Expire named source checkpoints after their exact closed-week successor exists."""

from collections.abc import Callable
from datetime import datetime, time, timedelta
from time import monotonic
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_reader import (
    ClosedLedgerPrefixProof,
    ClosedLedgerRetentionReader,
)
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.followup_wakeup import schedule_source_recheck
from aris.modules.lyra.followup_wakeup_repo import FollowupWakeupRepository
from aris.modules.lyra.retention_repo import RecordingRegistrationBusy, RetentionRepository
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementWorkRow
from aris.modules.lyra.trace_capsule_pins import retained_derivation_source_pin
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from aris.modules.lyra.trace_capsule_schemas import TraceCapsuleHeader, retire_trace_capsule
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_recording_pins import recording_needs_retired_trace_in_transaction
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan, TraceRetirement
from aris.modules.lyra.trace_retirement_service import TraceArtifactMaintenance
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository


class TraceCapsuleDetailMaintenance:
    repository = TraceCapsuleRepository

    def __init__(
        self,
        sessions: sessionmaker[Session],
        traces: TraceArtifactMaintenance,
        *,
        enabled: bool = False,
        closed_deadline: Callable[[], datetime | None] | None = None,
    ) -> None:
        if sessions.kw.get("bind") is not traces.sessions.kw.get("bind") or (
            enabled and not traces.enabled
        ):
            raise ValueError("Trace capsule retirement requires the same enabled source owner")
        self.sessions, self.traces, self.enabled = sessions, traces, enabled
        self.plans, self.clock = traces.plans, traces.clock
        self.wakeup = traces.wakeup
        self.closed_deadline = closed_deadline
        self.closed = ClosedLedgerRetentionReader()
        self.resumed_count, self.resume_more = 0, False

    def _proof(
        self, db: Session, id: UUID, expected: str | None = None
    ) -> tuple[TraceRetentionPlan, ClosedLedgerPrefixProof | None]:
        _, plan = self.traces._parent(db, id)
        segment = db.get(SegmentSetRetirementWorkRow, str(id))
        original = TraceRetirementWorkRepository(db).get(id)
        if (
            original is None
            or original.state != "completed"
            or original.scope_fingerprint != plan.fingerprint
            or segment is None
            or segment.state != "completed"
            or segment.scope_fingerprint != plan.fingerprint
        ):
            raise DomainError(
                "CONFLICT", "Original source and segment retirement is incomplete", 409
            )
        base = DerivationRetentionPlan.model_validate(plan.model_dump(exclude={"trace"}))
        return plan, self.closed.read_in_transaction(
            db, base, work_id=id, expected_receipt_fingerprint=expected
        )

    def discover(self) -> int:
        self.resumed_count, self.resume_more = 0, False
        if not self.enabled:
            return 0
        self.resumed_count = self._resume_after_boundary()
        count = 0
        with self.sessions() as db:
            self.traces._begin(db)
            repo = self.repository(db)
            for id in repo.discovery_ids(tuple(str(p) for p in self.plans)):
                plan, proof = self._proof(db, id)
                if proof is None:
                    continue
                now = self.traces._now()
                if now < plan.eligible_at(proof.receipt.week):
                    continue
                db.add(
                    self.repository.work_model(
                        work_id=str(id),
                        transient_guard=None,
                        scope_fingerprint=plan.fingerprint,
                        canonical_scope=canonical_trace(plan),
                        closed_receipt_fingerprint=proof.receipt.fingerprint,
                        state="ready",
                        failures=0,
                        after_revision=0,
                        retired_count=0,
                        removed_bytes=0,
                        created_at=now,
                        updated_at=now,
                        available_at=now,
                        reason=None,
                    )
                )
                db.flush()
                count += 1
            commit_owned_transaction(db)
        return count

    def _resume_after_boundary(self) -> int:
        resumed = 0
        with self.sessions() as db:
            self.traces._begin(db)
            now = self.traces._now()
            ids = self._wakeup_ids(db, now)
            for id in ids[:2]:
                row = self.repository(db).work(id, lock=True)
                if (
                    row is None
                    or row.state != "waiting"
                    or row.reason != "RETAINED_SOURCE_DEPENDENCY"
                    or row.failures >= 3
                    or row.available_at is None
                    or utc(row.available_at) <= now
                ):
                    continue
                plan, proof = self._proof(db, id, row.closed_receipt_fingerprint)
                if proof is None:
                    continue
                if (
                    TraceRetentionPlan.model_validate_json(row.canonical_scope) != plan
                    or row.scope_fingerprint != plan.fingerprint
                ):
                    raise DomainError("CONFLICT", "Waiting trace source scope differs", 409)
                if not (
                    utc(row.updated_at) < proof.boundary.closed_at <= now
                    and now >= plan.eligible_at(proof.receipt.week)
                ):
                    continue
                schedule_source_recheck(
                    db,
                    row,
                    phase=self._wakeup_phase(),
                    now=now,
                    source_fingerprint=proof.boundary.fingerprint,
                    source_updated_at=proof.boundary.closed_at,
                )
                resumed += 1
            commit_owned_transaction(db)
            self.resume_more = len(ids) == 3 and resumed > 0
        return resumed

    def _wakeup_ids(self, db: Session, now: datetime) -> tuple[UUID, ...]:
        return FollowupWakeupRepository(db).capsules_after_boundary(tuple(self.plans), now)

    def _wakeup_phase(self) -> Literal["trace_capsule", "empty_trace_position"]:
        return "trace_capsule"

    def _selected_detail(self, value: TraceRetirement) -> bool:
        p = value.provenance
        return bool(
            (p.before.residency and p.before.residency.open_runs)
            or (p.position.residency and p.position.residency.open_runs)
        )

    def _header(
        self, value: TraceRetirement, fingerprint: str, now: datetime
    ) -> TraceCapsuleHeader:
        return retire_trace_capsule(value, closed_receipt_fingerprint=fingerprint, retired_at=now)

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            return self.repository(db).next_due_at(tuple(str(p) for p in self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return self.repository(db).failed_count(tuple(str(p) for p in self.plans))

    def recent(self) -> tuple[dict[str, Any], ...]:
        with self.sessions() as db:
            return self.repository(db).recent(tuple(str(p) for p in self.plans))

    def retry(self, id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError(
                "RETENTION_NOT_CONFIGURED", "Trace capsule retirement is disabled", 503
            )
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Trace capsule retry requires an aware timestamp")
        with self.sessions() as db:
            self.traces._begin(db)
            row = self.repository(db).work(id, lock=True)
            if row is None:
                raise DomainError("NOT_FOUND", "Trace capsule work was not found", 404)
            plan, proof = self._proof(db, id, row.closed_receipt_fingerprint)
            if (
                proof is None
                or row.state != "failed"
                or utc(row.updated_at) != utc(expected_updated_at)
                or self.traces._now() < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Trace capsule retry status changed", 409)
            row.state, row.reason, row.failures = "ready", None, 0
            row.updated_at = row.available_at = self.traces._now()
            if self.wakeup is not None:
                self.wakeup(db, str(plan.plan_id))
            commit_owned_transaction(db)

    @staticmethod
    def _next_week(now: datetime, zone: str) -> datetime:
        local = now.astimezone(ZoneInfo(zone))
        day = local.date() + timedelta(days=7 - local.weekday())
        return utc(datetime.combine(day, time(0, 5), ZoneInfo(zone)))

    def run_once(self) -> dict[str, Any]:
        if not self.enabled:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        selected = None
        deadline = monotonic() + 10
        try:
            with self.sessions() as db:
                self.traces._begin(db)
                repo = self.repository(db)
                selected = repo.due_id(tuple(str(p) for p in self.plans), self.traces._now())
                if selected is None:
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                row = repo.work(selected, lock=True)
                if row is None or row.state not in {"ready", "waiting"}:
                    return {"state": "lost_work", "retired": 0, "removed_bytes": 0}
                plan = TraceRetentionPlan.model_validate_json(row.canonical_scope)
                UsageTraceRepository(db).lock("consumer", plan.trace.consumer_id)
                RetentionRepository(db).lock_pending_sources(shared=False)
                actual, proof = self._proof(db, selected, row.closed_receipt_fingerprint)
                if actual != plan or row.scope_fingerprint != plan.fingerprint:
                    raise DomainError(
                        "CONFLICT", "Exact closed source successor is unavailable", 409
                    )
                now = self.traces._now()
                if proof is None:
                    due = self.closed_deadline() if self.closed_deadline is not None else None
                    row.state, row.reason, row.updated_at = "waiting", "WAITING_CLOSED_PREFIX", now
                    row.available_at = (
                        max(now + timedelta(seconds=30), utc(due))
                        if due is not None
                        else self._next_week(now, plan.timezone)
                    )
                    commit_owned_transaction(db)
                    return {
                        "state": "waiting",
                        "retired": 0,
                        "removed_bytes": 0,
                        "reason": row.reason,
                    }
                if now < plan.eligible_at(proof.receipt.week):
                    raise DomainError(
                        "CONFLICT", "Current retention period protects this source", 409
                    )
                candidates = repo.candidates(selected, row.after_revision)
                originals = TraceRetirementRepository(db).get_many(tuple(c[0] for c in candidates))
                head = repo.head_revision(plan.trace.consumer_id)
                if head is None:
                    raise DomainError("CONFLICT", "Trace source head is unavailable", 409)
                retired = removed = 0
                stream_ids = RetentionRepository(db).pending_coverage_stream_ids(
                    plan.source.node_id, 65
                )
                if len(stream_ids) > 64:
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE", "Source stream inventory exceeds its budget", 503
                    )
                stream_floor = head - 1
                for stream_id in stream_ids:
                    stream = CoverageStreamRepository(db).get(stream_id)
                    if stream is None:
                        raise DomainError("CONFLICT", "Pending source stream disappeared", 409)
                    if stream.plan.configuration.trace.consumer_id == plan.trace.consumer_id:
                        if stream.plan.configuration.trace != plan.trace:
                            raise DomainError(
                                "CONFLICT", "Pending source configuration differs", 409
                            )
                        stream_floor = min(
                            stream_floor,
                            stream.position.source.revision if stream.position.source else 0,
                        )
                named_ids: list[UUID] = []
                named_ranges: list[tuple[int, int]] = []
                for id, revision, _ in candidates:
                    value = originals.get(id)
                    if value is None or value.plan != plan or value.work_id != selected:
                        raise DomainError("CONFLICT", "Original trace capsule scope differs", 409)
                    p = value.provenance
                    if p.position.revision != revision:
                        raise DomainError("CONFLICT", "Original source revision differs", 409)
                    if (
                        revision <= head - 2
                        and revision < stream_floor
                        and self._selected_detail(value)
                    ):
                        named_ids.append(id)
                        named_ranges.append((p.before.after_seq + 1, p.position.after_seq))
                # False for the full ID set proves every subset unblocked. A
                # false source result for the covering range likewise proves
                # every child range free; true never proves any child pinned.
                pending_sources = bool(named_ids) and recording_needs_retired_trace_in_transaction(
                    db, tuple(named_ids), deadline=deadline
                )
                exact_sources = pending_sources or (
                    bool(named_ranges)
                    and retained_derivation_source_pin(
                        db,
                        agent_id=plan.source.agent_id,
                        node_id=plan.source.node_id,
                        first_seq=min(first for first, _ in named_ranges),
                        last_seq=max(last for _, last in named_ranges),
                    )
                )
                if exact_sources:
                    # Keep the original exact per-source predicates on a small
                    # slice when a broad check cannot prove absence. Advance
                    # only through that slice, including a hit in a range gap.
                    candidates = candidates[:4]
                row.state, row.transient_guard, row.reason = "running", 1, None
                db.flush()
                after_revision = row.after_revision
                for id, revision, _ in candidates:
                    value = originals.get(id)
                    if value is None or value.plan != plan or value.work_id != selected:
                        raise DomainError("CONFLICT", "Original trace capsule scope differs", 409)
                    p = value.provenance
                    if p.position.revision != revision:
                        raise DomainError("CONFLICT", "Original source revision differs", 409)
                    named = self._selected_detail(value)
                    if named and (
                        revision > head - 2
                        or revision >= stream_floor
                        or (
                            pending_sources
                            and recording_needs_retired_trace_in_transaction(
                                db, (id,), deadline=deadline
                            )
                        )
                        or (
                            exact_sources
                            and retained_derivation_source_pin(
                                db,
                                agent_id=plan.source.agent_id,
                                node_id=plan.source.node_id,
                                first_seq=p.before.after_seq + 1,
                                last_seq=p.position.after_seq,
                            )
                        )
                    ):
                        after_revision = revision
                        continue
                    if named:
                        if not (
                            proof.receipt.covered_since
                            <= p.first_source_at
                            <= p.last_source_at
                            < proof.receipt.sealed_before
                        ):
                            raise DomainError(
                                "CONFLICT", "Source falls outside the closed week", 409
                            )
                        old = canonical_trace(value)
                        header = self._header(value, proof.receipt.fingerprint, now)
                        repo.replace(header, expected_original=old)
                        retired += 1
                        removed += len(old.encode()) - len(canonical_trace(header).encode())
                    after_revision = revision
                    if monotonic() >= deadline:
                        raise DomainError(
                            "RETRYABLE_DATABASE_ERROR", "Trace capsule budget elapsed", 503
                        )
                # Keep the work row clean during body writes and dependency
                # queries. Otherwise ORM autoflush rechecks the whole week's
                # counter aggregates once per capsule instead of once per batch.
                if not candidates:
                    pending = repo.first_remaining_named_revision(selected)
                    if pending is None:
                        row.state, row.reason, row.available_at = "completed", None, None
                    else:
                        after_revision = pending - 1
                        row.state, row.reason = "waiting", "RETAINED_SOURCE_DEPENDENCY"
                        row.available_at = self._next_week(now, plan.timezone)
                else:
                    row.state, row.reason, row.available_at = "ready", None, now
                row.after_revision = after_revision
                row.retired_count += retired
                row.removed_bytes += removed
                row.updated_at, row.transient_guard = now, None
                commit_owned_transaction(db)
                return {"state": row.state, "retired": retired, "removed_bytes": removed}
        except (DomainError, DBAPIError, ValueError, TypeError, KeyError, RecursionError) as error:
            if selected is None:
                raise
            code = (
                error.code
                if isinstance(error, DomainError)
                else (
                    database_failure(error)
                    if isinstance(error, DBAPIError)
                    else "DEPENDENCY_UNAVAILABLE"
                )
            )
            with self.sessions() as db:
                self.traces._begin(db)
                row = self.repository(db).work(selected, lock=True)
                if row is None or row.state == "completed":
                    return {"state": "lost_work", "retired": 0, "removed_bytes": 0}
                busy = isinstance(error, RecordingRegistrationBusy)
                if busy:
                    code = "WAITING_RECORDING_REGISTRATION"
                else:
                    row.failures += 1
                row.state = "waiting" if busy or row.failures < 3 else "failed"
                row.reason, row.updated_at = code, self.traces._now()
                row.available_at = (
                    None if row.state == "failed" else row.updated_at + timedelta(seconds=30)
                )
                commit_owned_transaction(db)
                return {"state": row.state, "retired": 0, "removed_bytes": 0, "reason": code}
