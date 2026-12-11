"""Close verified old weeks and atomically remove bounded ledger FK closures."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from time import monotonic
from typing import Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.closed_ledger_delete_repo import (
    DELETE_KEYS,
    deletion_plan,
    select_closed_prefix,
)
from aris.modules.lyra.closed_ledger_models import (
    ClosedLedgerDeletionRow,
    ClosedLedgerWorkRow,
)
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.closed_ledger_schemas import (
    ClosedLedgerSourceProof,
)
from aris.modules.lyra.daily_aggregate_schemas import (
    DailyAggregateDayReference,
    VerifiedDailyAggregateWeek,
)
from aris.modules.lyra.daily_aggregate_service import DailyAggregateVerifier
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.ledger_repo import UsageLedgerRepository, inconsistent
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, canonical_ledger
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.ledger_segment_schemas import CaptureLedgerSegment, ledger_read_configuration
from aris.modules.lyra.ledger_segment_service import LedgerSegmentService
from aris.modules.lyra.saved_day_sources import SavedDaySourceQuery, SavedDaySourcesService
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext


@dataclass(frozen=True)
class _ClosedLockHint:
    node_id: str
    boundary_fingerprint: str | None
    entries: tuple[UUID, ...]
    operations: tuple[UUID, ...]


@dataclass
class _ClosedStepDiagnostic:
    started: float = field(default_factory=monotonic)
    stage_started: float = field(default_factory=monotonic)
    stage: str = "index_old_tail"

    def enter(self, stage: str) -> None:
        self.stage, self.stage_started = stage, monotonic()

    def failure(self, error: Exception) -> dict[str, Any]:
        original = error.orig if isinstance(error, DBAPIError) else error
        state = getattr(original, "sqlstate", None)
        state = state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
        name = type(original).__name__
        name = name if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", name) else "UnknownError"
        statement = error.statement if isinstance(error, DBAPIError) else None
        now = monotonic()
        return {
            "stage": self.stage,
            "sqlstate": state,
            "error_class": name,
            "statement_sha256": hashlib.sha256(statement.encode()).hexdigest()
            if statement is not None
            else None,
            "elapsed_ms": round((now - self.started) * 1000, 3),
            "stage_elapsed_ms": round((now - self.stage_started) * 1000, 3),
        }


class ClosedLedgerMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[DerivationRetentionPlan, ...],
        actors: dict[UUID, ActorContext],
        *,
        enabled: bool = False,
        authoritative_days: Callable[
            [Session, VerifiedDailyAggregateWeek], tuple[DailyAggregateDayReference, ...]
        ]
        | None = None,
        clock: Callable[[], datetime] | None = None,
        timeout_ms: int = 10000,
    ) -> None:
        if type(timeout_ms) is not int or not 1000 <= timeout_ms <= 30000:
            raise ValueError("Closed ledger maintenance requires a finite transaction budget")
        if set(actors) != {p.plan_id for p in plans}:
            raise ValueError("Closed ledger maintenance requires each configured reading actor")
        self.sessions, self.plans, self.actors = sessions, plans, actors
        self.enabled, self.timeout_ms = enabled, timeout_ms
        if enabled and authoritative_days is None:
            raise ValueError("Closed ledger maintenance requires an authoritative day selector")
        self.authoritative_days = authoritative_days
        self.clock = clock or (lambda: datetime.now(UTC))
        self.verifier = DailyAggregateVerifier(sessions, plans, clock=self.clock)
        self.sources = SavedDaySourcesService(sessions, clock=self.clock)

    def _now(self) -> datetime:
        return utc(self.clock())

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return ClosedLedgerRepository(db).failed_count(
                tuple(p.source.node_id for p in self.plans)
            )

    def recent(self) -> tuple[dict[str, Any], ...]:
        if not self.enabled:
            return ()
        with self.sessions() as db:
            rows = ClosedLedgerRepository(db).recent(tuple(p.source.node_id for p in self.plans))
            return tuple(
                {
                    "work_id": r.work_id,
                    "node_id": r.node_id,
                    "state": r.state,
                    "retired_entries": r.retired_entries,
                    "retired_operations": r.retired_operations,
                    "retired_segments": r.retired_segments,
                    "through_revision": r.through_revision,
                    "recording_revision": r.recording_revision,
                    "reason": r.reason,
                    "next_due_at": utc(r.available_at).isoformat() if r.available_at else None,
                }
                for r in rows
            )

    def discover(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            ids = ClosedLedgerRepository(db).discovery_ids(
                tuple(str(p.plan_id) for p in self.plans)
            )
        count = 0
        for id in ids:
            try:
                with self.sessions() as db:
                    transaction_budget(db, 100, 1000, self.timeout_ms)
                    proof = self.verifier.verify_in_transaction(db, UUID(id))
                    if self._now() < proof.plan.eligible_at(proof.week):
                        continue
                    end = utc(
                        datetime.combine(
                            proof.week + timedelta(days=7), time.min, ZoneInfo(proof.plan.timezone)
                        )
                    )
                    now = self._now()
                    db.add(
                        ClosedLedgerWorkRow(
                            work_id=id,
                            node_id=proof.plan.source.node_id,
                            state="ready",
                            proof_fingerprint=proof.fingerprint,
                            canonical_proof=canonical_ledger(proof),
                            source_proof_fingerprint="0" * 64,
                            canonical_source_proof="",
                            sealed_before=end,
                            protected_since=end,
                            covered_since=utc(
                                datetime.combine(
                                    proof.week, time.min, ZoneInfo(proof.plan.timezone)
                                )
                            ),
                            prior_work_id=None,
                            prior_receipt_fingerprint=None,
                            receipt_fingerprint=None,
                            through_revision=0,
                            failures=0,
                            recording_revision=0,
                            retired_entries=0,
                            retired_operations=0,
                            retired_segments=0,
                            created_at=now,
                            updated_at=now,
                            available_at=now,
                        )
                    )
                    commit_owned_transaction(db)
                    count += 1
            except DomainError as error:
                if error.code not in {
                    "COVERAGE_BUILD_PENDING",
                    "DAILY_AGGREGATE_PENDING",
                    "CONFLICT",
                }:
                    raise
        return count

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            return ClosedLedgerRepository(db).next_due_at(
                tuple(p.source.node_id for p in self.plans)
            )

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError(
                "RETENTION_NOT_CONFIGURED", "Closed ledger maintenance is disabled", 503
            )
        with self.sessions() as db:
            row = ClosedLedgerRepository(db).work(work_id, lock=True)
            if row is None or row.node_id not in {p.source.node_id for p in self.plans}:
                raise DomainError("NOT_FOUND", "Closed ledger work was not found", 404)
            if row.state != "failed" or utc(row.updated_at) != utc(expected_updated_at):
                raise DomainError("CONFLICT", "Closed ledger retry status changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = self._now(), self._now()
            commit_owned_transaction(db)

    def _source_proof(
        self, db: Session, proof: VerifiedDailyAggregateWeek
    ) -> ClosedLedgerSourceProof:
        checks = []
        if self.authoritative_days is None:
            raise DomainError(
                "RETENTION_NOT_CONFIGURED", "Published-day selection is unavailable", 503
            )
        days = self.authoritative_days(db, proof)
        if (
            len(days) != 7
            or {d.day for d in days} != {proof.week + timedelta(days=i) for i in range(7)}
            or any(d not in proof.days for d in days)
        ):
            raise DomainError("CONFLICT", "Published sources differ from verified aggregates", 409)
        for day in days:
            status = self.sources.read_in_transaction(
                db,
                self.actors[proof.plan.plan_id],
                SavedDaySourceQuery(
                    node_id=proof.plan.source.node_id,
                    snapshot_id=day.snapshot_id,
                    expected_snapshot_fingerprint=day.snapshot_fingerprint,
                    include_session_context=False,
                ),
                freeze_ledger=True,
            )
            if (
                not status.ledger_check.sources_unchanged
                or not status.ledger_check.anchor_unchanged
            ):
                raise DomainError(
                    "CLOSED_SOURCE_CHANGED",
                    "Saved daily totals need a revision before detail retirement",
                    409,
                )
            checks.append(status.ledger_check)
        draft = ClosedLedgerSourceProof.model_construct(
            node_id=proof.plan.source.node_id,
            work_id=proof.work_id,
            daily_proof_fingerprint=proof.fingerprint,
            checked_through=UsageLedgerRepository(db).head(proof.plan.source.node_id),
            checks=tuple(checks),
            fingerprint="0" * 64,
        )
        return ClosedLedgerSourceProof.model_validate(
            {**draft.model_dump(), "fingerprint": draft.content_fingerprint()}
        )

    def _index_old_tail(self, work_id: UUID) -> None:
        with self.sessions() as db:
            work = ClosedLedgerRepository(db).work(work_id)
            if work is None:
                return
            latest = LedgerSegmentRepository(db).latest_reference(work.node_id)
            before = latest.head.revision if latest else 0
            rows = ClosedLedgerRepository(db).unindexed_tail(work.node_id, before)
            eligible = []
            for row in rows:
                if utc(row.end_at) > utc(work.sealed_before):
                    break
                eligible.append(row)
            if not eligible:
                return
            point = eligible[-1]
            target = UsageLedgerHead(
                node_id=work.node_id, revision=point.revision, fingerprint=point.fingerprint
            )
            config = ledger_read_configuration(work.node_id)
        LedgerSegmentService(self.sessions, configuration=config, clock=self.clock).capture(
            UsageTraceConsumeContext(request_id="closed-ledger-tail-" + str(work_id)),
            CaptureLedgerSegment(
                id=uuid5(work_id, "closed-tail/" + str(target.fingerprint)),
                target=target,
                previous=latest,
                expected_configuration_fingerprint=config.fingerprint,
            ),
        )

    def step(self) -> dict[str, Any]:
        if not self.enabled:
            return {"state": "disabled"}
        with self.sessions() as db:
            id = ClosedLedgerRepository(db).due_id(
                tuple(p.source.node_id for p in self.plans), self._now()
            )
        if id is None:
            return {"state": "idle"}
        diagnostic = _ClosedStepDiagnostic()
        try:
            self._index_old_tail(UUID(id))
            diagnostic.enter("prepare_lock_hint")
            hint = self._lock_hint(UUID(id))
            if hint is None:
                return {"state": "lost_work"}
            with self.sessions() as db:
                result = self._step_in_transaction(db, UUID(id), hint, diagnostic)
                diagnostic.enter("commit")
                commit_owned_transaction(db)
                return result
        except (DomainError, DBAPIError, ValueError, TypeError, KeyError, RecursionError) as error:
            failure = diagnostic.failure(error)
            code = (
                error.code
                if isinstance(error, DomainError)
                else database_failure(error)
                if isinstance(error, DBAPIError)
                else "DEPENDENCY_UNAVAILABLE"
            )
            with self.sessions() as db:
                row = ClosedLedgerRepository(db).work(UUID(id), lock=True)
                if row is None or row.state == "completed":
                    return {"state": "lost_work"}
                if (
                    isinstance(error, DBAPIError)
                    and failure["sqlstate"] == "55P03"
                    and failure["stage"] in {"operation_gates", "node_gate"}
                ):
                    if row.state == "failed":
                        return {"state": "lost_work"}
                    row.state, row.reason = "waiting", "WAITING_LEDGER_GATE"
                    row.updated_at = self._now()
                    row.available_at = row.updated_at + timedelta(seconds=5)
                    commit_owned_transaction(db)
                    return {"state": "waiting", "work_id": id, "reason": row.reason}
                row.failures += 1
                row.state = "failed" if row.failures >= 3 else "waiting"
                row.available_at = (
                    None if row.state == "failed" else self._now() + timedelta(seconds=30)
                )
                row.reason, row.updated_at = code, self._now()
                commit_owned_transaction(db)
                return {
                    "state": row.state,
                    "work_id": id,
                    "reason": code,
                    "diagnostic": failure,
                }

    def _protected_since(self, proof: VerifiedDailyAggregateWeek) -> datetime:
        today = self._now().astimezone(ZoneInfo(proof.plan.timezone)).date()
        return utc(
            datetime.combine(
                today - timedelta(days=today.weekday() + 7 * proof.plan.keep_complete_weeks),
                time.min,
                ZoneInfo(proof.plan.timezone),
            )
        )

    def _lock_hint(self, id: UUID) -> _ClosedLockHint | None:
        # This independent read grants no deletion authority. It only identifies
        # operation gates to acquire before the shared node gate. The owning
        # transaction revalidates the complete source and closure after locking.
        with self.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            transaction_budget(db, 100, 1000, self.timeout_ms)
            repo = ClosedLedgerRepository(db)
            work = repo.work(id)
            if work is None or work.state not in {"ready", "waiting"}:
                return None
            proof = VerifiedDailyAggregateWeek.model_validate_json(work.canonical_proof)
            prior = repo.prior_coverage(proof)
            covered_since = (
                utc(prior.covered_since) if prior is not None else utc(work.covered_since)
            )
            previous = repo.boundary(work.node_id)
            protected = self._protected_since(proof)
            candidates = select_closed_prefix(
                db,
                work.node_id,
                previous.segment.head.revision if previous else 0,
                utc(work.sealed_before),
                protected,
                covered_since,
            )
            plan = deletion_plan(db, candidates, protected_since=protected) if candidates else None
            return _ClosedLockHint(
                work.node_id,
                previous.fingerprint if previous else None,
                plan.entries if plan else (),
                plan.operations if plan else (),
            )

    def _step_in_transaction(
        self, db: Session, id: UUID, hint: _ClosedLockHint, diagnostic: _ClosedStepDiagnostic
    ) -> dict[str, Any]:
        diagnostic.enter("claim_work")
        deadline = monotonic() + self.timeout_ms / 1000
        transaction_budget(db, 100, 1000, self.timeout_ms)
        work = ClosedLedgerRepository(db).work(id, lock=True)
        if work is None or work.state not in {"ready", "waiting"}:
            return {"state": "lost_work"}
        diagnostic.enter("verify_daily_aggregates")
        proof = self.verifier.verify_in_transaction(db, id)
        if proof.fingerprint != work.proof_fingerprint:
            raise DomainError("CONFLICT", "Closed week aggregate sources changed", 409)
        eligible = utc(proof.plan.eligible_at(proof.week))
        if self._now() < eligible:
            work.state, work.reason, work.available_at = (
                "waiting",
                "WAITING_RETENTION_PERIOD",
                eligible,
            )
            work.updated_at = self._now()
            return {"state": "waiting", "work_id": str(id), "reason": work.reason}
        node, end = work.node_id, utc(work.sealed_before)
        prior = ClosedLedgerRepository(db).prior_coverage(proof)
        if work.retired_entries == 0:
            work.covered_since = (
                utc(prior.covered_since)
                if prior is not None
                else utc(datetime.combine(proof.week, time.min, ZoneInfo(proof.plan.timezone)))
            )
            work.prior_work_id = prior.work_id if prior is not None else None
            work.prior_receipt_fingerprint = (
                prior.receipt_fingerprint if prior is not None else None
            )
        protected = self._protected_since(proof)
        work.protected_since = protected
        ledger = UsageLedgerRepository(db)
        if node != hint.node_id:
            raise inconsistent()
        diagnostic.enter("operation_gates")
        ledger.lock_operations(hint.operations)
        diagnostic.enter("node_gate")
        ledger.lock("node", node, timeout_ms=None)
        diagnostic.enter("verify_locked_closure")
        previous = ClosedLedgerRepository(db).boundary(node)
        if (previous.fingerprint if previous else None) != hint.boundary_fingerprint:
            raise DomainError(
                "RETRYABLE_CONFLICT", "Closed boundary advanced before its batch", 503
            )
        before = previous.segment.head.revision if previous else 0
        candidates = select_closed_prefix(db, node, before, end, protected, utc(work.covered_since))
        prepared = deletion_plan(db, candidates, protected_since=protected) if candidates else None
        if (prepared.entries if prepared else ()) != hint.entries or (
            prepared.operations if prepared else ()
        ) != hint.operations:
            raise DomainError(
                "RETRYABLE_CONFLICT", "Closed dependency set changed before its gates", 503
            )
        if work.retired_entries == 0:
            diagnostic.enter("freeze_saved_day_sources")
            source = self._source_proof(db, proof)
            work.canonical_source_proof = canonical_ledger(source)
            work.source_proof_fingerprint = source.fingerprint
        else:
            source = ClosedLedgerSourceProof.model_validate_json(work.canonical_source_proof)
            if source.fingerprint != work.source_proof_fingerprint:
                raise inconsistent()
        diagnostic.enter("seal_source")
        work.state, work.reason, work.transient_guard = "running", None, 1
        db.flush()
        if prepared is None:
            remaining = ClosedLedgerRepository(db).remaining(node, end, before)
            if remaining > 128:
                raise DomainError(
                    "CLOSED_PREFIX_PINNED",
                    "Retained references prevent a bounded closed prefix",
                    409,
                )
            if previous is not None and previous.sealed_before < end:
                work.through_revision = previous.segment.head.revision
                ClosedLedgerRepository(db).advance_boundary(
                    work, proof, source, previous, previous, closed_at=self._now()
                )
            work.state, work.available_at, work.updated_at, work.transient_guard = (
                "completed",
                None,
                self._now(),
                None,
            )
            work.receipt_fingerprint = ClosedLedgerRepository.receipt(work, proof.week).fingerprint
            return {
                "state": "completed",
                "work_id": str(id),
                "deferred_boundary_entries": remaining,
            }
        last = prepared.segments[-1]
        work.through_revision = last.request.target.revision
        rows = dict(prepared.rows)
        work.recording_revision = max(
            (
                work.recording_revision,
                *(r["revision"] for r in rows["usage_recording_receipt_order"]),
            )
        )
        if previous is not None:
            old = ClosedLedgerRepository(db).segment_row(previous.segment.id)
            rows["usage_ledger_segments"] += (dict(old),)
        db.flush()
        authorization_order = (
            "usage_ledger_entries",
            "usage_ledger_operations",
            "usage_derivation_retirements",
            "usage_stable_recording_links",
            "usage_run_recordings",
            "usage_recording_jobs",
            "usage_recording_receipt_order",
            "usage_ledger_entry_retirements",
            "usage_ledger_operation_retirements",
            "usage_acceptance_retirements",
            "usage_stable_window_acceptances",
            "usage_stable_window_plans",
            "usage_stable_dispatch_states",
            "usage_derivations",
            "usage_ledger_claims",
            "usage_ledger_segments",
        )
        for name in authorization_order:
            diagnostic.enter("authorize:" + name)
            members = rows.get(name, ())
            key = DELETE_KEYS[name]
            for row in members:
                db.add(
                    ClosedLedgerDeletionRow(
                        work_id=str(id),
                        table_name=name,
                        row_id=row[key],
                        fingerprint=row.get(
                            "fingerprint",
                            row.get("result_fingerprint", row.get("request_fingerprint", "0" * 64)),
                        ),
                    )
                )
            if members:
                db.flush()
        diagnostic.enter("advance_boundary")
        boundary = ClosedLedgerRepository(db).advance_boundary(
            work, proof, source, previous, last, closed_at=self._now()
        )
        work.through_revision = boundary.segment.head.revision
        db.flush()
        for name in DELETE_KEYS:
            diagnostic.enter("delete:" + name)
            members = rows.get(name, ())
            if name == "usage_ledger_segments":
                members = tuple(sorted(members, key=lambda r: r["last_revision"], reverse=True))
            if name == "usage_ledger_entries":
                members = tuple(
                    sorted(members, key=lambda r: (r["kind"] != "reversal", -r["revision"]))
                )
            ClosedLedgerRepository(db).delete_members(name, members)
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Closed prefix transaction budget elapsed", 503
                )
        work.retired_entries += len(prepared.entries)
        work.retired_operations += len(prepared.operations)
        work.retired_segments += len(rows["usage_ledger_segments"])
        diagnostic.enter("finish_counts")
        db.flush()
        ClosedLedgerRepository(db).clear_authority(id)
        work.state, work.available_at, work.updated_at, work.transient_guard = (
            "ready",
            self._now(),
            self._now(),
            None,
        )
        return {
            "state": "ready",
            "work_id": str(id),
            "retired_entries": len(prepared.entries),
            "retired_operations": len(prepared.operations),
        }
