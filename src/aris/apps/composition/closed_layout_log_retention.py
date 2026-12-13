"""Dispose a complete original layout only after every dispatched child is retired."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.derived_log_retention import (
    DerivedLogRetention,
    registered_progress_consumers,
)
from aris.apps.composition.enqueued_log_retention import (
    ACCEPTED,
    DISPATCHED,
    EXCEPTIONS,
    OBSERVED,
    PRIMARY,
    ClosedEnqueuedChain,
    EnqueuedLogRetention,
)
from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
from aris.core.closed_log_service import ClosedLogGroup, ClosedLogMaintenance, ClosedLogPolicy
from aris.core.commands.budgets import database_failure, owned_transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.db_wakeup import notify_database_work
from aris.core.progress_log_recovery import ProgressLogRecovery
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.relay.schemas import EventSelector
from aris.core.time import utc
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan


class ClosedLayoutLogRetention:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[TraceRetentionPlan, ...],
        *,
        layout_method: StableResidencyLayoutMethod | None = None,
        enabled: bool = False,
        clock: Callable[[], datetime],
        subscribers: Callable[[], tuple[EventSelector, ...]] = registered_progress_consumers,
    ) -> None:
        self.sessions, self.plans, self.enabled, self.clock = sessions, plans, enabled, clock
        self.history = EnqueuedLogRetention(
            sessions,
            plans,
            layout_method=layout_method,
            enabled=enabled,
            clock=clock,
            subscribers=subscribers,
        )
        self.policy = ClosedLogPolicy(
            event_types=(OBSERVED, DISPATCHED, ACCEPTED),
            exception_types=EXCEPTIONS,
            dependent_types=("lyra.usage.derivation_recorded", PRIMARY),
            context_fingerprint=layout_method.fingerprint if layout_method else "0" * 64,
        )
        self.core = ClosedLogMaintenance(self.policy, subscribers)
        self.recovery = ProgressLogRecovery(self.core.failure_count, self.core.completed)
        self.derivations = DerivedLogRetention(
            sessions,
            plans,
            enabled=enabled,
            clock=clock,
            subscribers=subscribers,
        )
        self.pending: dict[
            str,
            tuple[
                TraceRetentionPlan,
                ProgressLogScope,
                ProgressLogScope,
                tuple[ClosedEnqueuedChain, ...] | None,
            ],
        ] = {}
        self.failures: dict[str, int] = {}
        self.available: dict[str, datetime] = {}

    def _scope(
        self, db: Session, source: ProgressLogScope, *, recover: bool = True, lock: bool = False
    ) -> ProgressLogScope:
        base = source.model_copy(
            update={
                "id": uuid5(
                    NAMESPACE_URL,
                    "aris.core.closed-layout:" + source.fingerprint + self.policy.fingerprint,
                ),
                "policy_fingerprint": self.policy.fingerprint,
            }
        )
        return self.recovery.current(db, base, lock=lock) if recover else base

    def retry_scope(self, expected_id: UUID, expected_fingerprint: str) -> ProgressLogScope:
        if not self.enabled:
            raise DomainError("CONFLICT", "Closed layout cleanup is disabled", 409)
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            for plan in self.plans:
                source = self.history._scope(db, plan)
                if source is None or not self.history.core.completed(db, source):
                    continue
                derived = self.derivations._scope(db, plan)
                if derived is None or not self.derivations.core.completed(db, derived):
                    continue
                base = self._scope(db, source, recover=False)
                if self.recovery.current(db, base).id != expected_id:
                    continue
                current = self.recovery.retry_in_transaction(
                    db, base, expected_id, expected_fingerprint
                )
                notify_database_work(db, RETENTION_WAKE_CHANNEL, str(plan.plan_id))
                commit_owned_transaction(db)
                return current
        raise DomainError("CONFLICT", "Original closed layout scope is unavailable", 409)

    def discover(self) -> int:
        if not self.enabled:
            return 0
        count = 0
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            for plan in self.plans:
                source = self.history._scope(db, plan)
                if source is None or not self.history.core.completed(db, source):
                    continue
                derived = self.derivations._scope(db, plan)
                if derived is None or not self.derivations.core.completed(db, derived):
                    continue
                scope = self._scope(db, source)
                key = str(scope.id)
                if key in self.pending or self.core.completed(db, scope):
                    continue
                for old in tuple(self.pending):
                    if self.pending[old][2].aggregate_id == scope.aggregate_id:
                        for mapping in (self.pending, self.available, self.failures):
                            mapping.pop(old, None)
                self.pending[key] = (plan, source, scope, None)
                self.failures[key] = self.core.failure_count(db, scope)
                if self.failures[key] < 3:
                    self.available[key] = utc(self.clock())
                    count += 1
        return count

    def candidates(
        self, db: Session, plan: TraceRetentionPlan, source: ProgressLogScope
    ) -> tuple[ClosedEnqueuedChain, ...]:
        return tuple(
            chain
            for chain in self.history.layouts(db, source, plan)
            if not chain.candidates and len(chain.parents) <= 4096
        )

    def failed_count(self) -> int:
        return sum(n >= 3 for n in self.failures.values())

    def next_due_at(self) -> datetime | None:
        return min(self.available.values()) if self.enabled and self.available else None

    def run_once(self) -> dict[str, str | int]:
        key = next((key for key, due in self.available.items() if due <= utc(self.clock())), None)
        if not self.enabled or key is None:
            return {"state": "idle"}
        plan, source, scope, pending = self.pending[key]
        try:
            if pending is None:
                with (
                    self.sessions() as db,
                    db.begin(),
                    owned_transaction_budget(db, 1000, 2000, 10000),
                ):
                    if self.history._scope(db, plan) != source:
                        raise DomainError(
                            "PROGRESS_PREFIX_CHANGED", "Closed source prefix advanced", 409
                        )
                    pending = self.candidates(db, plan, source)
                self.pending[key] = (plan, source, scope, pending)
            chosen, remaining = pending[:1], pending[1:]
            with (
                self.sessions() as db,
                db.begin(),
                owned_transaction_budget(db, 1000, 2000, 10000),
            ):
                if (
                    self.history._scope(db, plan) != source
                    or self._scope(db, source, lock=True) != scope
                ):
                    raise DomainError(
                        "PROGRESS_PREFIX_CHANGED", "Closed source or attempt advanced", 409
                    )
                removed = 0
                if chosen:
                    chain = chosen[0]
                    assert self.history.reader is not None
                    disposed = self.history.reader.disposed_layouts_in_transaction(
                        db,
                        self.history.proofs[str(source.id)],
                        (chain.reference,),
                    )
                    if chain.reference.layout_key in disposed:
                        group = ClosedLogGroup(
                            key=chain.reference.layout_key,
                            facts=chain.parents,
                            dependent_aggregate_ids=(
                                chain.reference.layout_key,
                                *(str(a.derivation_id) for a in chain.reference.acceptances),
                            ),
                        )
                        if self.core.removable(db, group):
                            removed = self.core.expire(db, scope, group)
                if not remaining:
                    self.core.complete(db, scope)
                commit_owned_transaction(db)
            if remaining:
                self.pending[key] = (plan, source, scope, remaining)
                self.available[key] = utc(self.clock())
            else:
                self.pending.pop(key, None)
                self.available.pop(key, None)
            return {
                "state": "ready" if remaining else "completed",
                "pairs": removed,
                "rows": removed * 3,
            }
        except (DomainError, DBAPIError) as error:
            if isinstance(error, DomainError) and error.code == "PROGRESS_GATE_BUSY":
                self.available[key] = utc(self.clock()) + timedelta(seconds=5)
                return {"state": "waiting", "reason": error.code}
            if isinstance(error, DomainError) and error.code == "PROGRESS_PREFIX_CHANGED":
                self.pending.pop(key, None)
                self.available.pop(key, None)
                return {"state": "superseded"}
            code = error.code if isinstance(error, DomainError) else database_failure(error)
            self.failures[key] = self.failures.get(key, 0) + 1
            try:
                with (
                    self.sessions() as db,
                    db.begin(),
                    owned_transaction_budget(db, 1000, 2000, 10000),
                ):
                    self.failures[key] = self.core.record_failure(db, scope, code)
                    commit_owned_transaction(db)
            except DBAPIError:
                pass
            if self.failures[key] < 3:
                self.available[key] = utc(self.clock()) + timedelta(seconds=30)
            else:
                self.available.pop(key, None)
            return {"state": "waiting" if self.failures[key] < 3 else "failed", "reason": code}
