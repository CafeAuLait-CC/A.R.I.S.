"""Discard prepared source leaves only behind their genuine expired-position successor."""

from datetime import datetime, timedelta
from time import monotonic
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerPrefixProof
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.empty_position_models import EmptyTracePositionWorkRow
from aris.modules.lyra.followup_wakeup import schedule_source_recheck
from aris.modules.lyra.followup_wakeup_repo import FollowupWakeupRepository
from aris.modules.lyra.pipeline_retirement_models import PipelineRetirementWorkRow
from aris.modules.lyra.pipeline_retirement_repo import PipelineRetirementRepository
from aris.modules.lyra.recording_pipeline_repo import RecordingPipelineRepository
from aris.modules.lyra.retention_repo import RecordingRegistrationBusy, RetentionRepository
from aris.modules.lyra.trace_capsule_pins import retained_derivation_source_pin
from aris.modules.lyra.trace_capsule_repo import TraceCapsuleRepository
from aris.modules.lyra.trace_capsule_service import TraceCapsuleDetailMaintenance
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_recording_pins import recording_needs_retired_trace_in_transaction
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan


class PipelineBatchRowMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        capsules: TraceCapsuleDetailMaintenance,
        *,
        enabled: bool = False,
    ) -> None:
        if sessions.kw.get("bind") is not capsules.sessions.kw.get("bind") or (
            enabled and not capsules.enabled
        ):
            raise ValueError("Pipeline row exit requires the same enabled expired-source owner")
        self.sessions, self.capsules, self.enabled = sessions, capsules, enabled
        self.resumed_count, self.resume_more = 0, False
        self.plans, self.traces = capsules.plans, capsules.traces

    def _proof(
        self, db: Session, id: UUID, expected: str | None = None
    ) -> tuple[TraceRetentionPlan, ClosedLedgerPrefixProof | None]:
        plan, proof = self.capsules._proof(db, id, expected)
        cap = TraceCapsuleRepository(db).work(id)
        if (
            cap is None
            or cap.scope_fingerprint != plan.fingerprint
            or cap.canonical_scope != canonical_trace(plan)
            or (expected is not None and cap.closed_receipt_fingerprint != expected)
        ):
            raise DomainError("CONFLICT", "Expired pipeline source owner differs", 409)
        return plan, proof

    def discover(self) -> int:
        self.resumed_count, self.resume_more = 0, False
        if not self.enabled:
            return 0
        self.resumed_count = self._resume_after_capsule()
        with self.sessions() as db:
            self.traces._begin(db)
            ids = PipelineRetirementRepository(db).discovery_ids(tuple(str(p) for p in self.plans))
        count = 0
        for id in ids:
            with self.sessions() as db:
                self.traces._begin(db)
                cap = TraceCapsuleRepository(db).work(id, lock=True)
                repo = PipelineRetirementRepository(db)
                if cap is None or repo.work(id) is not None:
                    continue
                plan, proof = self._proof(db, id, cap.closed_receipt_fingerprint)
                now = self.traces._now()
                if proof is None or now < plan.eligible_at(proof.receipt.week):
                    continue
                original_count, original_bytes = repo.totals(id)
                if not 1 <= original_count <= 65536 or not 1 <= original_bytes <= 64 * 1024 * 1024:
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE",
                        "Pipeline source-week inventory exceeds its budget",
                        503,
                    )
                db.add(
                    PipelineRetirementWorkRow(
                        work_id=str(id),
                        transient_guard=None,
                        scope_fingerprint=plan.fingerprint,
                        canonical_scope=canonical_trace(plan),
                        source_work_fingerprint=proof.work_fingerprint,
                        closed_receipt_fingerprint=proof.receipt.fingerprint,
                        original_count=original_count,
                        original_bytes=original_bytes,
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
                commit_owned_transaction(db)
                count += 1
        return count

    def _resume_after_capsule(self) -> int:
        resumed = 0
        with self.sessions() as db:
            self.traces._begin(db)
            now = self.traces._now()
            ids = FollowupWakeupRepository(db).pipelines_after_capsule(tuple(self.plans), now)
            for id in ids[:2]:
                row = PipelineRetirementRepository(db).work(id, lock=True)
                cap = TraceCapsuleRepository(db).work(id)
                empty = db.get(EmptyTracePositionWorkRow, str(id))
                total = (cap.retired_count if cap else 0) + (empty.retired_count if empty else 0)
                source_updated = (
                    max(utc(x.updated_at) for x in (cap, empty) if x is not None)
                    if cap is not None
                    else now
                )
                if (
                    row is None
                    or cap is None
                    or row.state != "waiting"
                    or row.reason != "WAITING_TRACE_CAPSULE_DETAIL"
                    or row.failures >= 3
                    or row.available_at is None
                    or utc(row.available_at) <= now
                    or cap.state not in {"ready", "waiting", "completed"}
                    or total <= row.retired_count
                    or not utc(row.updated_at) < source_updated <= now
                ):
                    continue
                plan, proof = self._proof(db, id, row.closed_receipt_fingerprint)
                if proof is None:
                    continue
                if empty is not None and (
                    empty.state not in {"ready", "waiting", "completed", "failed"}
                    or empty.scope_fingerprint != plan.fingerprint
                    or empty.canonical_scope != canonical_trace(plan)
                    or empty.closed_receipt_fingerprint != proof.receipt.fingerprint
                ):
                    raise DomainError("CONFLICT", "Nonresident source owner differs", 409)
                if (
                    TraceRetentionPlan.model_validate_json(row.canonical_scope) != plan
                    or row.scope_fingerprint != plan.fingerprint
                    or row.source_work_fingerprint != proof.work_fingerprint
                ):
                    raise DomainError("CONFLICT", "Waiting pipeline source scope differs", 409)
                if now < plan.eligible_at(proof.receipt.week):
                    continue
                schedule_source_recheck(
                    db,
                    row,
                    phase="pipeline_batch",
                    now=now,
                    source_fingerprint=proof.receipt.fingerprint,
                    source_updated_at=source_updated,
                    source_retired_count=total,
                )
                resumed += 1
            commit_owned_transaction(db)
            self.resume_more = len(ids) == 3 and resumed > 0
        return resumed

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            return PipelineRetirementRepository(db).next_due_at(tuple(str(p) for p in self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return PipelineRetirementRepository(db).failed_count(tuple(str(p) for p in self.plans))

    def recent(self) -> tuple[dict[str, Any], ...]:
        if not self.enabled:
            return ()
        with self.sessions() as db:
            return PipelineRetirementRepository(db).recent(tuple(str(p) for p in self.plans))

    def retry(self, id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Pipeline row exit is disabled", 503)
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Pipeline retry requires an aware timestamp")
        with self.sessions() as db:
            self.traces._begin(db)
            row = PipelineRetirementRepository(db).work(id, lock=True)
            if row is None:
                raise DomainError("NOT_FOUND", "Pipeline retirement work was not found", 404)
            _, proof = self._proof(db, id, row.closed_receipt_fingerprint)
            now = self.traces._now()
            if (
                proof is None
                or row.state != "failed"
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Pipeline retirement retry status changed", 409)
            row.state, row.reason, row.failures = "ready", None, 0
            row.updated_at = row.available_at = now
            if self.traces.wakeup is not None:
                self.traces.wakeup(db, str(proof.plan.plan_id))
            commit_owned_transaction(db)

    def run_once(self) -> dict[str, Any]:
        if not self.enabled:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        selected = None
        deadline = monotonic() + 10
        try:
            with self.sessions() as db:
                self.traces._begin(db)
                repo = PipelineRetirementRepository(db)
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
                now = self.traces._now()
                if actual != plan or row.scope_fingerprint != plan.fingerprint:
                    raise DomainError("CONFLICT", "Pipeline source configuration changed", 409)
                if proof is None:
                    row.state, row.reason, row.updated_at = "waiting", "WAITING_CLOSED_PREFIX", now
                    due = self.capsules.closed_deadline() if self.capsules.closed_deadline else None
                    row.available_at = (
                        max(now + timedelta(seconds=30), utc(due))
                        if due
                        else self.capsules._next_week(now, plan.timezone)
                    )
                    commit_owned_transaction(db)
                    return {
                        "state": row.state,
                        "retired": 0,
                        "removed_bytes": 0,
                        "reason": row.reason,
                    }
                if proof.work_fingerprint != row.source_work_fingerprint or now < plan.eligible_at(
                    proof.receipt.week
                ):
                    raise DomainError("CONFLICT", "Pipeline source-week proof differs", 409)
                candidates = repo.candidates(selected, row.after_revision)
                ids = tuple(id for id, _ in candidates)
                bindings = (
                    RecordingPipelineRepository(db).retirement_bindings(ids, closed=proof)
                    if ids
                    else {}
                )
                head = TraceCapsuleRepository(db).head_revision(plan.trace.consumer_id)
                if head is None:
                    raise DomainError("CONFLICT", "Pipeline consumer head is unavailable", 409)
                streams = RetentionRepository(db).pending_coverage_stream_ids(
                    plan.source.node_id, 65
                )
                if len(streams) > 64:
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE", "Pipeline pending stream budget exceeded", 503
                    )
                stream_floor = head - 1
                for id in streams:
                    stream = CoverageStreamRepository(db).get(id)
                    if stream is None:
                        raise DomainError("CONFLICT", "Pipeline source stream disappeared", 409)
                    if stream.plan.configuration.trace.consumer_id == plan.trace.consumer_id:
                        if stream.plan.configuration.trace != plan.trace:
                            raise DomainError(
                                "CONFLICT", "Pipeline pending stream scope differs", 409
                            )
                        stream_floor = min(
                            stream_floor,
                            stream.position.source.revision if stream.position.source else 0,
                        )
                pending = bool(ids) and recording_needs_retired_trace_in_transaction(
                    db, ids, deadline=deadline
                )
                exact = pending or (
                    bool(ids)
                    and retained_derivation_source_pin(
                        db,
                        agent_id=plan.source.agent_id,
                        node_id=plan.source.node_id,
                        first_seq=min(value.first_seq for value in bindings.values()),
                        last_seq=max(value.last_seq for value in bindings.values()),
                    )
                )
                if exact:
                    candidates = candidates[:4]
                deleting = []
                after = row.after_revision
                for id, revision in candidates:
                    value = bindings[id]
                    if value.configuration.trace != plan.trace or value.revision != revision:
                        raise DomainError("CONFLICT", "Pipeline source binding changed", 409)
                    after = revision
                    if revision > head - 2 or revision >= stream_floor:
                        continue
                    if pending and recording_needs_retired_trace_in_transaction(
                        db, (id,), deadline=deadline
                    ):
                        continue
                    if exact and retained_derivation_source_pin(
                        db,
                        agent_id=plan.source.agent_id,
                        node_id=plan.source.node_id,
                        first_seq=value.first_seq,
                        last_seq=value.last_seq,
                    ):
                        continue
                    deleting.append(id)
                row.state, row.transient_guard, row.reason = "running", 1, None
                db.flush()
                if deleting:
                    repo.delete(tuple(deleting))
                remaining, remaining_bytes = repo.totals(selected)
                prior_removed = row.removed_bytes
                if not candidates:
                    pending_revision = repo.first_remaining_revision(selected)
                    if pending_revision is None:
                        row.state, row.reason, row.available_at = "completed", None, None
                    else:
                        after = pending_revision - 1
                        cap = TraceCapsuleRepository(db).work(selected)
                        due = (
                            utc(cap.available_at)
                            if cap and cap.available_at
                            else self.capsules._next_week(now, plan.timezone)
                        )
                        row.state, row.reason = "waiting", "WAITING_TRACE_CAPSULE_DETAIL"
                        row.available_at = max(now + timedelta(seconds=30), due)
                else:
                    row.state, row.reason, row.available_at = "ready", None, now
                row.retired_count = row.original_count - remaining
                row.removed_bytes = row.original_bytes - remaining_bytes
                row.after_revision, row.updated_at, row.transient_guard = after, now, None
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Pipeline retirement budget elapsed", 503
                    )
                commit_owned_transaction(db)
                return {
                    "state": row.state,
                    "retired": len(deleting),
                    "removed_bytes": row.removed_bytes - prior_removed,
                    **({"reason": row.reason} if row.reason else {}),
                }
        except (DomainError, DBAPIError, ValueError, TypeError, KeyError, RecursionError) as error:
            if selected is None:
                raise
            code = (
                error.code
                if isinstance(error, DomainError)
                else database_failure(error)
                if isinstance(error, DBAPIError)
                else "DEPENDENCY_UNAVAILABLE"
            )
            with self.sessions() as db:
                self.traces._begin(db)
                row = PipelineRetirementRepository(db).work(selected, lock=True)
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
