"""One explicit normal dispatch family, with complete producer versions and retained anchors."""

import json
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.derived_log_retention import registered_progress_consumers
from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
from aris.core.child_log_schemas import (
    ChildLogFact,
    ChildLogGroup,
    ChildLogPolicy,
    ChildLogVersionRange,
)
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.commands.budgets import (
    database_failure,
    owned_transaction_budget,
)
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.db_wakeup import notify_database_work
from aris.core.derived_log_schemas import AcceptedLogMetadata
from aris.core.progress_log_recovery import ProgressLogRecovery
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.relay.schemas import EventSelector
from aris.core.time import natural_week_start_utc, utc
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerPrefixProof
from aris.modules.lyra.derived_log_reader import ClosedDerivedLogReference
from aris.modules.lyra.enqueued_log_reader import (
    ClosedEnqueuedLayoutReference,
    ClosedEnqueuedLogReader,
    StablePlanSourceReference,
    original_layout_key,
)
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.stable_window_recording_schemas import RecordAcceptedStableWindow
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_intervals import IntervalContract

PRIMARY = "lyra.usage.stable_dispatch.enqueued"
OBSERVED = "lyra.usage.stable_plan.observed"
DISPATCHED = "lyra.usage.stable_plan.dispatched"
ACCEPTED = "lyra.usage.stable_window_accepted"
EXCEPTIONS = ("lyra.usage.stable_dispatch.retry", "lyra.usage.stable_dispatch.blocked")


class PlanMetadata(IntervalContract):
    layout_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: int = Field(ge=1, strict=True)
    next_window: int = Field(ge=0, strict=True)
    planned_windows: int = Field(ge=0, strict=True)
    state_at_record: Literal["open", "closed"]
    source_record_id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    previous_fingerprint: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    quota_usage_available: Literal[False]


class AttemptMetadata(IntervalContract):
    layout_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: int = Field(ge=1, strict=True)
    plan_version: int = Field(ge=1, strict=True)
    failures: int = Field(ge=0, le=0, strict=True)
    code: None
    available_at: AwareDatetime
    quota_usage_available: Literal[False]


class EnqueuedCandidate(IntervalContract):
    group: ChildLogGroup
    reference: ClosedEnqueuedLayoutReference


class ClosedEnqueuedChain(IntervalContract):
    reference: ClosedEnqueuedLayoutReference
    parents: tuple[ChildLogFact, ...]
    candidates: tuple[EnqueuedCandidate, ...]


def original_layout_chain(
    layout: str,
    facts: tuple[ChildLogFact, ...],
    anchors: tuple[ChildLogFact, ...],
    retired: tuple[ChildLogVersionRange, ...],
    scope: ProgressLogScope,
) -> ClosedEnqueuedChain | None:
    """No missing version, later transition or exception can become normal by omission."""
    try:
        if any(f.event.event_type in EXCEPTIONS for f in facts):
            return None
        plans, attempts = [], []
        for fact in facts:
            e = fact.event
            if max(e.recorded_at, e.occurred_at) >= scope.before:
                return None
            if e.event_type in (OBSERVED, DISPATCHED):
                p = PlanMetadata.model_validate(e.payload)
                if (
                    e.aggregate_type != "stable_window_dispatch_plan"
                    or e.aggregate_id != layout
                    or p.layout_key != layout
                    or p.version != e.aggregate_version
                    or e.causation_id != p.source_record_id
                    or p.next_window > p.planned_windows
                ):
                    return None
                plans.append((fact, p))
            elif e.event_type == PRIMARY:
                a = AttemptMetadata.model_validate(e.payload)
                if (
                    e.aggregate_type != "stable_dispatch_attempt"
                    or e.aggregate_id != layout
                    or a.layout_key != layout
                    or a.version != e.aggregate_version
                    or a.available_at != e.recorded_at
                ):
                    return None
                attempts.append((fact, a))
            else:
                return None
        plans.sort(key=lambda item: item[1].version)
        if not plans:
            return None
        prior = None
        for index, (fact, value) in enumerate(plans, start=1):
            if value.version != index or value.previous_fingerprint != (
                prior.fingerprint if prior else None
            ):
                return None
            if prior is None:
                if fact.event.event_type != OBSERVED or value.next_window != 0:
                    return None
            elif (
                value.planned_windows < prior.planned_windows
                or (prior.state_at_record == "closed" and value.state_at_record != "closed")
                or fact.event.recorded_at < plans[index - 2][0].event.recorded_at
            ):
                return None
            elif fact.event.event_type == OBSERVED:
                if value.next_window != prior.next_window:
                    return None
            elif (
                value.next_window <= prior.next_window
                or value.planned_windows != prior.planned_windows
                or value.state_at_record != prior.state_at_record
                or value.source_record_id != prior.source_record_id
            ):
                return None
            prior = value
        if (
            prior is None
            or prior.state_at_record != "closed"
            or prior.next_window != prior.planned_windows
        ):
            return None
        if len(anchors) != prior.planned_windows or not anchors:
            return None
        parsed = [AcceptedLogMetadata.model_validate(f.event.payload) for f in anchors]
        if len({v.run_id for v in parsed}) != 1 or len({v.window_key for v in parsed}) != len(
            parsed
        ):
            return None
        reference = ClosedEnqueuedLayoutReference(
            layout_key=layout,
            run_id=parsed[0].run_id,
            plan_sources=tuple(
                StablePlanSourceReference(
                    version=p.version,
                    transition="observed" if f.event.event_type == OBSERVED else "dispatched",
                    record_id=p.source_record_id,
                    recorded_at=f.event.recorded_at,
                )
                for f, p in plans
            ),
            source_record_ids=tuple(
                sorted(
                    {p.source_record_id for _, p in plans}
                    | {f.event.causation_id for f in anchors},
                    key=str,
                )
            ),
            acceptances=tuple(
                ClosedDerivedLogReference(
                    derivation_id=RecordAcceptedStableWindow(
                        key=p.window_key, expected_acceptance_fingerprint=p.fingerprint
                    ).derivation_id,
                    source_record_id=f.event.causation_id,
                    window_key=p.window_key,
                    acceptance_fingerprint=p.fingerprint,
                )
                for f, p in zip(anchors, parsed, strict=True)
            ),
        )
        parents = tuple(
            sorted((*[f for f, _ in plans], *anchors), key=lambda f: str(f.event.event_id))
        )
        primary_ids = {str(f.event.event_id) for f, _ in attempts}
        parent_payloads = tuple(
            json.dumps(parent.event.payload, sort_keys=True) for parent in parents
        )
        if any(identifier in body for body in parent_payloads for identifier in primary_ids):
            return None
        groups = tuple(ChildLogGroup(primary=f, parents=parents) for f, _ in attempts)
        parent_fp = ChildLogGroup.fingerprint_parents(parents)
        covered: set[int] = set()
        for item in retired:
            if item.aggregate_id != layout:
                continue
            if (
                item.parent_fingerprint != parent_fp
                or item.last_version > 32768
                or item.last_version - item.first_version + 1 > 32768
            ):
                return None
            versions = set(range(item.first_version, item.last_version + 1))
            if covered & versions:
                return None
            covered.update(versions)
        attempts.sort(key=lambda item: item[1].version)
        seen = set()
        prior_plan_version = 0
        dispatched = tuple(p for f, p in plans if f.event.event_type == DISPATCHED)
        for fact, a in attempts:
            if (
                a.version in seen
                or a.version in covered
                or (a.plan_version < 2 or a.plan_version > len(plans))
                or a.version > len(dispatched)
                or dispatched[a.version - 1].version != a.plan_version
            ):
                return None
            seen.add(a.version)
            target, resulting = plans[a.plan_version - 2], plans[a.plan_version - 1]
            if (
                fact.event.causation_id != plans[0][0].event.event_id
                or resulting[0].event.event_type != DISPATCHED
                or resulting[1].previous_fingerprint != target[1].fingerprint
                or a.plan_version <= prior_plan_version
                or fact.event.recorded_at < resulting[0].event.recorded_at
            ):
                return None
            prior_plan_version = a.plan_version
        all_versions = seen | covered
        if (
            not all_versions
            or max(all_versions) > 32768
            or all_versions != set(range(1, len(dispatched) + 1))
        ):
            return None
        by_id = {g.primary.event.event_id: g for g in groups}
        return ClosedEnqueuedChain(
            reference=reference,
            parents=parents,
            candidates=tuple(
                EnqueuedCandidate(group=by_id[f.event.event_id], reference=reference)
                for f, _ in attempts
            ),
        )
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def original_chain(
    layout: str,
    facts: tuple[ChildLogFact, ...],
    anchors: tuple[ChildLogFact, ...],
    retired: tuple[ChildLogVersionRange, ...],
    scope: ProgressLogScope,
) -> tuple[EnqueuedCandidate, ...]:
    chain = original_layout_chain(layout, facts, anchors, retired, scope)
    return chain.candidates if chain is not None else ()


class EnqueuedLogRetention:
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
        if enabled and layout_method is None:
            raise ValueError("Enqueued logs require the original explicit producer layout method")
        self.sessions, self.plans, self.enabled, self.clock = sessions, plans, enabled, clock
        self.method = layout_method
        self.reader = ClosedEnqueuedLogReader(plans, layout_method) if layout_method else None
        self.policy = ChildLogPolicy(
            primary_type=PRIMARY,
            parent_types=(OBSERVED, DISPATCHED),
            anchor_type=ACCEPTED,
            exception_types=EXCEPTIONS,
            context_fingerprint=layout_method.fingerprint if layout_method else "0" * 64,
        )
        self.core = ChildLogMaintenance(self.policy, subscribers)
        self.recovery = ProgressLogRecovery(self.core.failure_count, self.core.completed)
        self.proofs: dict[str, ClosedLedgerPrefixProof] = {}
        self.pending: dict[
            str, tuple[TraceRetentionPlan, ProgressLogScope, tuple[EnqueuedCandidate, ...] | None]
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
        if self.reader is None:
            return None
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
                "aris.core.enqueued-progress:" + proof.fingerprint + self.policy.fingerprint,
            ),
            policy_fingerprint=self.policy.fingerprint,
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
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            for plan in self.plans:
                scope = self._scope(db, plan)
                if (
                    scope is not None
                    and str(scope.id) not in self.pending
                    and not self.core.completed(db, scope)
                ):
                    obsolete = [
                        k
                        for k, (_, old, _) in self.pending.items()
                        if old.aggregate_id == scope.aggregate_id and k != str(scope.id)
                    ]
                    for key in obsolete:
                        for mapping in (self.pending, self.available, self.proofs, self.failures):
                            mapping.pop(key, None)
                    key = str(scope.id)
                    self.pending[key] = (plan, scope, None)
                    self.failures[key] = self.core.failure_count(db, scope)
                    if self.failures[key] < 3:
                        self.available[key] = utc(self.clock())
                        count += 1
        return count

    def _anchors(
        self, db: Session, scope: ProgressLogScope, plan: TraceRetentionPlan
    ) -> dict[str, list[ChildLogFact]]:
        method = self.method
        assert method is not None
        runs = self.core.candidate_anchors(
            db,
            scope,
            field="run_id",
            parent=OBSERVED,
            target=lambda run: original_layout_key(plan, method, run),
        )
        anchors, rejected = self.core.facts(db, scope, anchor_filter=("run_id", runs))
        selected = set(runs)
        by_layout: dict[str, list[ChildLogFact]] = defaultdict(list)
        for fact in anchors:
            try:
                data = AcceptedLogMetadata.model_validate(fact.event.payload)
                if (
                    data.run_id not in selected
                    or data.window_key in rejected
                    or fact.event.aggregate_type != "accepted_stable_window"
                    or fact.event.aggregate_id != data.window_key
                    or fact.event.aggregate_version != 1
                    or data.node_id != plan.source.node_id
                ):
                    continue
                by_layout[original_layout_key(plan, method, data.run_id)].append(fact)
            except (ValueError, TypeError, KeyError):
                continue
        return by_layout

    def layouts(
        self, scope: ProgressLogScope, plan: TraceRetentionPlan
    ) -> tuple[ClosedEnqueuedChain, ...]:
        if self.method is None:
            return ()
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            if self._scope(db, plan) != scope:
                raise DomainError("PROGRESS_PREFIX_CHANGED", "Stable prefix changed", 409)
            by_layout = self._anchors(db, scope, plan)
            history, bad = self.core.facts(db, scope, ids=tuple(sorted(by_layout)))
            retired = self.core.retired_versions(db, scope)

        # All inputs are detached facts. Reconstructing large original chains
        # needs no connection. Each write still locks and checks its own scope.
        grouped: dict[str, list[ChildLogFact]] = defaultdict(list)
        for fact in history:
            grouped[fact.event.aggregate_id].append(fact)
        result: list[ClosedEnqueuedChain] = []
        for key in sorted(grouped):
            if key not in bad:
                chain = original_layout_chain(
                    key, tuple(grouped[key]), tuple(by_layout[key]), retired, scope
                )
                if chain is not None:
                    result.append(chain)
        return tuple(result)

    def candidates(
        self, scope: ProgressLogScope, plan: TraceRetentionPlan
    ) -> tuple[EnqueuedCandidate, ...]:
        return tuple(c for chain in self.layouts(scope, plan) for c in chain.candidates)

    def failed_count(self) -> int:
        return sum(n >= 3 for n in self.failures.values())

    def next_due_at(self) -> datetime | None:
        return min(self.available.values()) if self.enabled and self.available else None

    def run_once(self) -> dict[str, str | int]:
        if not self.enabled or not self.pending:
            return {"state": "idle"}
        key = next((k for k, due in self.available.items() if due <= utc(self.clock())), None)
        if key is None:
            return {"state": "idle"}
        plan, scope, candidates = self.pending[key]
        try:
            if candidates is None:
                candidates = self.candidates(scope, plan)
                self.pending[key] = (plan, scope, candidates)
            stop = min(32, len(candidates))
            while stop > 1 and (
                len({a.window_key for c in candidates[:stop] for a in c.reference.acceptances})
                > 2048
                or len(
                    {
                        str(f.event.event_id)
                        for c in candidates[:stop]
                        for f in (c.group.primary, *c.group.parents)
                    }
                )
                > 8192
            ):
                stop -= 1
            batch, remaining = candidates[:stop], candidates[stop:]
            with (
                self.sessions() as db,
                db.begin(),
                owned_transaction_budget(db, 1000, 2000, 10000),
            ):
                if self._scope(db, plan, lock_recovery=True) != scope:
                    raise DomainError("PROGRESS_PREFIX_CHANGED", "Stable prefix changed", 409)
                selected = (
                    self.core.removable_groups(db, tuple(c.group for c in batch)) if batch else ()
                )
                if selected:
                    assert self.reader is not None
                    ids = {g.primary.event.event_id for g in selected}
                    refs = {
                        c.reference.layout_key: c.reference
                        for c in batch
                        if c.group.primary.event.event_id in ids
                    }
                    disposed = self.reader.disposed_layouts_in_transaction(
                        db, self.proofs[key], tuple(refs.values())
                    )
                    selected = tuple(
                        g for g in selected if g.primary.event.aggregate_id in disposed
                    )
                removed = self.core.expire(db, scope, selected) if selected else 0
                if not remaining:
                    self.core.complete(db, scope)
                commit_owned_transaction(db)
            if remaining:
                self.pending[key] = (plan, scope, remaining)
                self.available[key] = utc(self.clock())
            else:
                self.pending.pop(key, None)
                self.proofs.pop(key, None)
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
                for mapping in (self.pending, self.available, self.proofs):
                    mapping.pop(key, None)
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
