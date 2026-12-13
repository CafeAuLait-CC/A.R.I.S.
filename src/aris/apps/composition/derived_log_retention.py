"""Compose retained normal source anchors with public closed-source disposal facts."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
from aris.core.commands.budgets import (
    database_failure,
    owned_transaction_budget,
    transaction_budget,
)
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.db_wakeup import notify_database_work
from aris.core.derived_log_schemas import AcceptedLogFact, DerivedLogGroup, DerivedLogPolicy
from aris.core.derived_log_service import DerivedLogMaintenance
from aris.core.progress_log_recovery import ProgressLogRecovery
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.relay.schemas import EventSelector
from aris.core.time import natural_week_start_utc, utc
from aris.modules.lyra.closed_ledger_reader import (
    ClosedLedgerPrefixProof,
)
from aris.modules.lyra.derived_log_reader import ClosedDerivedLogReader, ClosedDerivedLogReference
from aris.modules.lyra.stable_window_recording_schemas import RecordAcceptedStableWindow
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.nova.notifications import ReservationNotificationConsumer
from aris.modules.nova.usage_digest_consumer import WEEKLY_DIGEST_EVENT

POLICY = DerivedLogPolicy(
    primary_type="lyra.usage.derivation_recorded",
    primary_aggregate="usage_derivation",
    anchor_type="lyra.usage.stable_window_accepted",
    anchor_aggregate="accepted_stable_window",
)


def registered_progress_consumers() -> tuple[EventSelector, ...]:
    # These are the two application EventRelay registrations. New registrations
    # must join this catalog before their selectors can be enabled.
    return (*ReservationNotificationConsumer.definition.events, WEEKLY_DIGEST_EVENT)


class DerivedLogRetention:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[TraceRetentionPlan, ...],
        *,
        enabled: bool = False,
        clock: Callable[[], datetime],
        subscribers: Callable[[], tuple[EventSelector, ...]] = registered_progress_consumers,
    ) -> None:
        self.sessions, self.plans, self.enabled, self.clock = sessions, plans, enabled, clock
        self.reader = ClosedDerivedLogReader(plans)
        self.proofs: dict[str, ClosedLedgerPrefixProof] = {}
        self.core = DerivedLogMaintenance(POLICY, subscribers)
        self.recovery = ProgressLogRecovery(self.core.failure_count, self.core.completed)
        self.pending: dict[
            str,
            tuple[TraceRetentionPlan, ProgressLogScope, tuple[DerivedLogGroup, ...] | None],
        ] = {}
        self.failures: dict[str, int] = {}
        self.available: dict[str, datetime] = {}

    def _scope(
        self,
        db: Session,
        plan: TraceRetentionPlan,
        *,
        recover: bool = True,
        lock_recovery: bool = False,
    ) -> ProgressLogScope | None:
        proof = self.reader.proof_in_transaction(db, plan)
        if proof is None or proof.receipt.through_revision < 1:
            return None
        before = datetime.fromisoformat(
            natural_week_start_utc(
                proof.receipt.completed_at.isoformat(), plan.timezone, plan.keep_complete_weeks
            )
        )
        if proof.receipt.sealed_before > before:
            return None
        scope = ProgressLogScope(
            id=uuid5(
                NAMESPACE_URL,
                "aris.core.derived-progress:" + proof.fingerprint + POLICY.fingerprint,
            ),
            policy_fingerprint=POLICY.fingerprint,
            aggregate_id=plan.source.node_id,
            through_version=proof.receipt.through_revision,
            before=before,
            source_evidence_fingerprint=proof.fingerprint,
        )
        if recover:
            scope = self.recovery.current(db, scope, lock=lock_recovery)
        self.proofs[str(scope.id)] = proof
        return scope

    def retry_scope(self, expected_id: UUID, expected_fingerprint: str) -> ProgressLogScope:
        if not self.enabled:
            raise DomainError("CONFLICT", "Progress cleanup is disabled", 409)
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            for plan in self.plans:
                base = self._scope(db, plan, recover=False)
                if base is None or self.recovery.current(db, base).id != expected_id:
                    continue
                current = self.recovery.retry_in_transaction(
                    db, base, expected_id, expected_fingerprint
                )
                notify_database_work(db, RETENTION_WAKE_CHANNEL, str(plan.plan_id))
                commit_owned_transaction(db)
                return current
        raise DomainError("CONFLICT", "Original closed progress scope is unavailable", 409)

    def discover(self) -> int:
        if not self.enabled:
            return 0
        count = 0
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 100, 5000, 10000),
        ):
            for plan in self.plans:
                scope = self._scope(db, plan)
                if (
                    scope is not None
                    and str(scope.id) not in self.pending
                    and not self.core.completed(db, scope)
                ):
                    # A newer completed prefix subsumes unfinished older metadata.
                    obsolete = [
                        k
                        for k, (_, old, _) in self.pending.items()
                        if old.aggregate_id == scope.aggregate_id and k != str(scope.id)
                    ]
                    for old_key in obsolete:
                        self.pending.pop(old_key, None)
                        self.available.pop(old_key, None)
                        self.proofs.pop(old_key, None)
                        self.failures.pop(old_key, None)
                    self.pending[str(scope.id)] = (plan, scope, None)
                    self.failures[str(scope.id)] = self.core.failure_count(db, scope)
                    if self.failures[str(scope.id)] < 3:
                        self.available[str(scope.id)] = utc(self.clock())
                        count += 1
        return count

    def failed_count(self) -> int:
        return sum(value >= 3 for value in self.failures.values())

    def next_due_at(self) -> datetime | None:
        return min(self.available.values()) if self.enabled and self.available else None

    def candidates(self, db: Session, scope: ProgressLogScope) -> tuple[DerivedLogGroup, ...]:
        primaries, anchors = self.core.candidates(db, scope)
        by_id: dict[UUID, list[AcceptedLogFact]] = {}
        for anchor in anchors:
            id = RecordAcceptedStableWindow(
                key=anchor.metadata.window_key,
                expected_acceptance_fingerprint=anchor.metadata.fingerprint,
            ).derivation_id
            by_id.setdefault(id, []).append(anchor)
        return tuple(
            DerivedLogGroup(primary=primary, anchor=by_id[primary.metadata.record_id][0])
            for primary in sorted(primaries, key=lambda p: str(p.target.event_id))
            if len(by_id.get(primary.metadata.record_id, ())) == 1
        )

    def run_once(self) -> dict[str, str | int]:
        if not self.enabled or not self.pending:
            return {"state": "idle"}
        key = next((k for k, due in self.available.items() if due <= utc(self.clock())), None)
        if key is None:
            return {"state": "idle"}
        plan, scope, candidates = self.pending[key]
        try:
            if candidates is None:
                with (
                    self.sessions() as db,
                    db.begin(),
                    owned_transaction_budget(db, 100, 5000, 30000),
                ):
                    if self._scope(db, plan) != scope:
                        raise DomainError(
                            "PROGRESS_PREFIX_CHANGED", "Closed progress source advanced", 409
                        )
                    candidates = self.candidates(db, scope)
                self.pending[key] = (plan, scope, candidates)
            batch, remaining = candidates[:32], candidates[32:]
            with (
                self.sessions() as db,
                db.begin(),
                owned_transaction_budget(db, 100, 5000, 10000),
            ):
                if self._scope(db, plan, lock_recovery=True) != scope:
                    raise DomainError(
                        "PROGRESS_PREFIX_CHANGED", "Closed progress source advanced", 409
                    )
                if batch:
                    selected = self.core.removable_groups(db, batch)
                    if selected:
                        disposed = self.reader.disposed_in_transaction(
                            db,
                            self.proofs[key],
                            tuple(
                                ClosedDerivedLogReference(
                                    derivation_id=g.primary.metadata.record_id,
                                    source_record_id=g.anchor.source_record_id,
                                    window_key=g.anchor.metadata.window_key,
                                    acceptance_fingerprint=g.anchor.metadata.fingerprint,
                                )
                                for g in selected
                            ),
                        )
                        selected = tuple(
                            g for g in selected if g.primary.metadata.record_id in disposed
                        )
                    removed = self.core.expire(db, scope, selected) if selected else 0
                else:
                    removed = 0
                if not remaining:
                    self.core.complete(db, scope)
                commit_owned_transaction(db)
            if remaining:
                self.pending[key] = (plan, scope, remaining)
            else:
                del self.pending[key]
                self.proofs.pop(key, None)
            if remaining:
                self.available[key] = utc(self.clock())
            else:
                self.available.pop(key, None)
            return {
                "state": "ready" if remaining else "completed",
                "groups": removed,
                "rows": removed * 3,
            }
        except (DomainError, DBAPIError) as error:
            if isinstance(error, DomainError) and error.code == "PROGRESS_GATE_BUSY":
                self.available[key] = utc(self.clock()) + timedelta(seconds=5)
                return {"state": "waiting", "reason": error.code}
            if isinstance(error, DomainError) and error.code == "PROGRESS_PREFIX_CHANGED":
                # A newer closed prefix will rediscover the remaining exact metadata.
                # The obsolete cache is not a completed deletion and is not a failure.
                self.pending.pop(key, None)
                self.proofs.pop(key, None)
                self.available.pop(key, None)
                return {"state": "superseded"}
            code = error.code if isinstance(error, DomainError) else database_failure(error)
            self.failures[key] = self.failures.get(key, 0) + 1
            try:
                with self.sessions() as db:
                    transaction_budget(db, 100, 1000, 3000)
                    self.failures[key] = self.core.record_failure(db, scope, code)
                    commit_owned_transaction(db)
            except DBAPIError:
                # The process-local bound still stops retries when storage is unavailable.
                pass
            if self.failures[key] < 3:
                self.available[key] = utc(self.clock()) + timedelta(seconds=30)
            else:
                self.available.pop(key, None)
            return {
                "state": "waiting" if self.failures[key] < 3 else "failed",
                "reason": error.code if isinstance(error, DomainError) else database_failure(error),
            }
