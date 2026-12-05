"""Two original normal coverage families after the real sealed working-proof exit."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.derived_log_retention import registered_progress_consumers
from aris.core.child_log_schemas import ChildLogFact, ChildLogGroup, ChildLogPolicy
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.time import natural_week_start_utc, utc
from aris.modules.lyra.coverage_log_reader import (
    ClosedCoverageBuild,
    ClosedCoverageLogReader,
    CoverageLogStep,
)
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan

SOURCE = "lyra.usage.coverage_build_source_built"
CAPTURED = "lyra.usage.processing_coverage_captured"
ADMITTED = "lyra.usage.coverage_build_admitted"
SOURCE_POLICY = ChildLogPolicy(
    primary_type=SOURCE,
    parent_types=(CAPTURED, ADMITTED),
    context_fingerprint="92" * 32,
    version_receipts=False,
)
CAPTURED_POLICY = ChildLogPolicy(
    primary_type=CAPTURED,
    parent_types=(ADMITTED,),
    context_fingerprint="93" * 32,
    version_receipts=False,
)


def following_week(value: datetime, timezone: str) -> datetime:
    start = datetime.fromisoformat(natural_week_start_utc(utc(value).isoformat(), timezone, 0))
    return (start.astimezone(ZoneInfo(timezone)) + timedelta(days=7)).astimezone(UTC)


class CoverageLogRetention:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[TraceRetentionPlan, ...],
        *,
        enabled: bool = False,
        clock: Callable[[], datetime],
    ) -> None:
        self.sessions, self.plans, self.enabled, self.clock = sessions, plans, enabled, clock
        self.reader = ClosedCoverageLogReader()
        self.source = ChildLogMaintenance(SOURCE_POLICY, registered_progress_consumers)
        self.captured = ChildLogMaintenance(CAPTURED_POLICY, registered_progress_consumers)
        self.pending: dict[str, tuple[ClosedCoverageBuild, datetime, int]] = {}
        self.available: dict[str, datetime] = {}
        self.failures: dict[str, int] = {}
        self.after: str | None = None
        self.finished = False
        self.discovery_more = False
        self.period: datetime | None = None
        self.epoch: tuple[str, ...] | None = None
        self.blocked: dict[str, int] = {}
        self.pinned: dict[str, int] = {}
        self.inventories: dict[
            str,
            tuple[
                tuple[ChildLogFact, ...], frozenset[str], tuple[ChildLogFact, ...], frozenset[str]
            ],
        ] = {}

    def _before(self) -> datetime:
        if not self.plans:
            raise ValueError("Coverage log maintenance requires configured source plans")
        return min(
            datetime.fromisoformat(
                natural_week_start_utc(
                    utc(self.clock()).isoformat(), p.timezone, p.keep_complete_weeks
                )
            )
            for p in self.plans
        )

    @staticmethod
    def _scope(
        fact: ClosedCoverageBuild, before: datetime, policy: ChildLogPolicy
    ) -> ProgressLogScope:
        return ProgressLogScope(
            id=uuid5(
                NAMESPACE_URL,
                "aris.core.coverage-proof:"
                + fact.fingerprint
                + policy.fingerprint
                + before.isoformat(),
            ),
            policy_fingerprint=policy.fingerprint,
            aggregate_id=fact.seal.node_id,
            through_version=fact.seal.through_revision + 1,
            before=before,
            source_evidence_fingerprint=fact.fingerprint,
        )

    def _configured(self, fact: ClosedCoverageBuild) -> bool:
        return any(
            fact.plan.configuration.trace == p.trace
            and fact.plan.request.query.timezone == p.timezone
            and fact.plan.source.query == p.source
            for p in self.plans
        )

    def discover(self) -> int:
        if not self.enabled:
            return 0
        before = self._before()
        nodes = tuple(sorted({p.source.node_id for p in self.plans}))
        with self.sessions() as db:
            transaction_budget(db, 1000, 2000, 10000)
            epoch = self.reader.discovery_epoch(db, nodes, before)
        if self.period != before or (self.finished and self.epoch != epoch):
            self.period, self.after, self.finished, self.epoch = before, None, False, epoch
            self.blocked.clear()
        if self.epoch is None:
            self.epoch = epoch
        self.discovery_more = not self.finished
        if self.finished:
            return 0
        if len(self.pending) >= 3:
            self.discovery_more = False
            return 0
        count = 0
        with self.sessions() as db:
            transaction_budget(db, 1000, 2000, 10000)
            ids = self.reader.candidates(
                db, tuple(sorted({p.source.node_id for p in self.plans})), before, self.after
            )
            for id in ids:
                self.after = str(id)
                fact = self.reader.read_in_transaction(db, id, before)
                if fact is None or not self._configured(fact):
                    continue
                fixed_before = following_week(
                    max(fact.plan.created_at, fact.seal.last_step_at),
                    fact.plan.request.query.timezone,
                )
                if fixed_before > before:
                    continue
                a, b = (
                    self._scope(fact, fixed_before, SOURCE_POLICY),
                    self._scope(fact, fixed_before, CAPTURED_POLICY),
                )
                done_a, done_b = self.source.completed(db, a), self.captured.completed(db, b)
                if done_a != done_b:
                    raise DomainError(
                        "CONFLICT", "Coverage log phases have different completion state", 409
                    )
                key = str(a.id)
                if done_a or key in self.pending or key in self.blocked:
                    continue
                self.failures[key] = self.source.failure_count(db, a)
                if self.failures[key] < 3:
                    self.pending[key] = (fact, fixed_before, fact.seal.first_revision)
                    self.available[key] = utc(self.clock())
                    count += 1
        self.finished = len(ids) < 2
        self.discovery_more = not self.finished
        return count

    def failed_count(self) -> int:
        return sum(v >= 3 for v in self.failures.values())

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        due = list(self.available.values())
        if self.blocked:
            due.extend(following_week(utc(self.clock()), p.timezone) for p in self.plans)
        return min(due) if due else None

    def blocked_count(self) -> int:
        return len(self.blocked)

    def remaining_count(self) -> int:
        return sum(self.blocked.values())

    @staticmethod
    def _one(
        facts: tuple[ChildLogFact, ...], predicate: Callable[[ChildLogFact], bool]
    ) -> ChildLogFact | None:
        values = tuple(f for f in facts if predicate(f))
        return values[0] if len(values) == 1 else None

    def _groups(
        self, db: Session, fact: ClosedCoverageBuild, before: datetime, revisions: tuple[int, ...]
    ) -> tuple[tuple[ChildLogGroup, ...], tuple[ChildLogGroup, ...], int]:
        proof_by_revision = {r: fact.seal.proofs[r - fact.seal.first_revision] for r in revisions}
        ids = (str(fact.plan.request.id), *(str(v.manifest_id) for v in fact.seal.proofs))
        a, b = self._scope(fact, before, SOURCE_POLICY), self._scope(fact, before, CAPTURED_POLICY)
        key = str(a.id)
        if key not in self.inventories:
            first, rejected_first = self.source.facts(db, a, ids=ids)
            second, rejected_second = self.captured.facts(db, b, ids=ids)
            self.inventories[key] = first, rejected_first, second, rejected_second
        first, rejected_first, second, rejected_second = self.inventories[key]
        if set(ids) & (rejected_first | rejected_second):
            return (), (), len(revisions)
        admitted = self._one(
            second,
            lambda f: (
                f.event.event_type == ADMITTED
                and f.event.actor == "system:lyra"
                and f.event.occurred_at == f.event.recorded_at
                and type(f.event.payload.get("source_revision")) is int
                and f.event.payload.get("quota_usage_available") is False
                and f.event.event_id == fact.plan.event_id
                and f.event.aggregate_id == str(fact.plan.request.id)
                and f.event.aggregate_type == "usage_coverage_build"
                and f.event.aggregate_version == 1
                and f.event.causation_id == fact.plan.request.id
                and f.event.recorded_at == fact.plan.created_at
                and f.event.payload
                == {
                    "plan_id": str(fact.plan.request.id),
                    "fingerprint": fact.plan.fingerprint,
                    "source_revision": 0,
                    "quota_usage_available": False,
                }
            ),
        )
        if admitted is None:
            return (), (), len(revisions)
        sources = self.reader.sources_in_transaction(db, fact, revisions)
        groups_a, groups_b = [], []
        present = 0
        for revision, proof in proof_by_revision.items():
            source = sources.get(revision)
            steps = tuple(
                f
                for f in first
                if f.event.event_type == SOURCE and f.event.aggregate_version == revision + 1
            )
            step = steps[0] if len(steps) == 1 else None
            captures = tuple(
                f
                for f in second
                if f.event.event_type == CAPTURED and f.event.aggregate_id == str(proof.manifest_id)
            )
            capture = captures[0] if len(captures) == 1 else None
            present += bool(steps or captures)
            # Neither a missing stage1 event nor a missing domain row authorizes stage2.
            if source is None or step is None or capture is None:
                continue
            e, c = step.event, capture.event
            if not (
                e.actor == c.actor == "system:lyra"
                and e.occurred_at == e.recorded_at
                and c.occurred_at == c.recorded_at
                and type(e.payload.get("source_revision")) is int
                and e.payload.get("quota_usage_available") is False
                and type(c.payload.get("ledger_revision")) is int
                and e.aggregate_id == str(fact.plan.request.id)
                and e.aggregate_type == "usage_coverage_build"
                and e.aggregate_version == revision + 1
                and e.causation_id == fact.plan.request.id
                and e.payload
                == {
                    "plan_id": str(fact.plan.request.id),
                    "fingerprint": proof.step_fingerprint,
                    "source_revision": revision,
                    "quota_usage_available": False,
                }
                and c.aggregate_type == "usage_processing_coverage"
                and c.aggregate_version == 1
                and c.causation_id == source.request.id
                and c.payload.get("manifest_id") == str(proof.manifest_id)
                and c.payload.get("node_id") == fact.seal.node_id
                and c.payload.get("fingerprint") == proof.manifest_fingerprint
                and c.payload.get("ledger_revision") == fact.plan.request.ledger.revision
                and c.payload.get("quota_usage_available") is False
                and isinstance(c.payload.get("complete_within_source_window"), bool)
                and c.recorded_at <= e.recorded_at
                and self.reader.matches(
                    fact,
                    source,
                    CoverageLogStep(
                        revision=revision, event_id=e.event_id, created_at=e.recorded_at
                    ),
                )
            ):
                continue
            groups_a.append(ChildLogGroup(primary=step, parents=(capture, admitted)))
            groups_b.append(ChildLogGroup(primary=capture, parents=(admitted,)))
        return tuple(groups_a), tuple(groups_b), present

    def run_once(self) -> dict[str, str | int]:
        if not self.enabled:
            return {"state": "idle"}
        key = next((k for k, due in self.available.items() if due <= utc(self.clock())), None)
        if key is None:
            return {"state": "idle"}
        original, before, after = self.pending[key]
        a, b = (
            self._scope(original, before, SOURCE_POLICY),
            self._scope(original, before, CAPTURED_POLICY),
        )
        try:
            started = monotonic()
            with self.sessions() as db:
                transaction_budget(db, 1000, 2000, 10000)
                revisions = tuple(range(after, min(after + 32, original.seal.through_revision + 1)))
                current = self.reader.read_in_transaction(
                    db, original.plan.request.id, before, lock=True, revisions=revisions
                )
                if current != original or not self._configured(original):
                    raise DomainError("CONFLICT", "Original completed coverage seal changed", 409)
                first, second, present = self._groups(db, original, before, revisions)
                allowed_a = self.source.removable_groups(db, first) if first else ()
                allowed_b = self.captured.removable_groups(db, second) if second else ()
                ids_a = {g.primary.event.event_id for g in allowed_a}
                ids_b = {g.primary.event.event_id for g in allowed_b}
                pairs = tuple(
                    (x, y)
                    for x, y in zip(first, second, strict=True)
                    if x.primary.event.event_id in ids_a and y.primary.event.event_id in ids_b
                )
                removed_a = self.source.expire(db, a, tuple(x for x, _ in pairs)) if pairs else 0
                removed_b = self.captured.expire(db, b, tuple(y for _, y in pairs)) if pairs else 0
                if removed_a != removed_b:
                    raise DomainError("CONFLICT", "Coverage log phases differ", 409)
                finished = revisions[-1] == original.seal.through_revision
                pinned = self.pinned.get(key, 0) + present - removed_a
                if finished and not pinned:
                    self.source.complete(db, a)
                    self.captured.complete(db, b)
                if monotonic() - started >= 10:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Coverage log batch budget exceeded", 503
                    )
                commit_owned_transaction(db)
            self.pinned[key] = pinned
            if finished:
                if pinned:
                    self.blocked[key] = pinned
                self.inventories.pop(key, None)
                self.pinned.pop(key, None)
                del self.pending[key]
                self.available.pop(key, None)
                self.discovery_more = not self.finished
            else:
                self.pending[key] = (original, before, revisions[-1] + 1)
                self.available[key] = utc(self.clock())
            return {
                "state": "blocked" if finished and pinned else "completed" if finished else "ready",
                "remaining": pinned,
                "reason": "COVERAGE_LOG_DEPENDENCIES_PINNED" if finished and pinned else "",
                "proofs": removed_a,
                "events": removed_a * 2,
                "rows": removed_a * 6,
            }
        except (DomainError, DBAPIError) as error:
            code = error.code if isinstance(error, DomainError) else database_failure(error)
            with self.sessions() as db:
                transaction_budget(db, 1000, 2000, 10000)
                failures = self.source.record_failure(db, a, code)
                commit_owned_transaction(db)
            self.failures[key] = failures
            if self.failures[key] >= 3:
                self.available.pop(key, None)
                self.pending.pop(key, None)
                self.inventories.pop(key, None)
                self.pinned.pop(key, None)
                self.discovery_more = not self.finished
            else:
                self.available[key] = utc(self.clock()) + timedelta(seconds=30)
            return {"state": "failed" if self.failures[key] >= 3 else "waiting", "reason": code}
