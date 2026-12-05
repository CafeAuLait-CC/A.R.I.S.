"""Explicit day-grain maintenance and typed proof for later prefix retirement."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.coverage_rollup import SavedCoverageRollup
from aris.modules.lyra.daily_aggregate_models import DailyAggregateWorkRow
from aris.modules.lyra.daily_aggregate_repo import DailyAggregateRepository
from aris.modules.lyra.daily_aggregate_schemas import (
    DailyAggregateDayReference,
    DailyAggregateRetirement,
    VerifiedDailyAggregateWeek,
    aggregate_daily_rollup,
    aggregate_net_removed_bytes,
)
from aris.modules.lyra.daily_aggregate_work_repo import DailyAggregateWorkRepository
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork


class DailyAggregateVerifier:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[DerivationRetentionPlan, ...],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not 1 <= len(plans) <= 8 or len({p.plan_id for p in plans}) != len(plans):
            raise ValueError("Daily aggregate maintenance requires distinct explicit plans")
        self.sessions = sessions
        self.plans = {
            p.plan_id: DerivationRetentionPlan.model_validate(p.model_dump()) for p in plans
        }
        self.clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Daily aggregate maintenance requires an aware clock")
        return value.astimezone(UTC)

    def _parent(self, db: Session, id: UUID) -> tuple[WeekRetentionWork, DerivationRetentionPlan]:
        work = RetentionWorkRepository(db).get(id)
        plan = self.plans.get(work.request.plan_id) if work else None
        if work is None or plan is None:
            raise DomainError("PERMISSION_DENIED", "Day aggregates are outside this worker", 403)
        if (
            work.state != "completed"
            or work.stage != "done"
            or work.detail.get("proof_day_index") != 7
            or work.request.definition_fingerprint != plan.definition_fingerprint
            or work.request.source != plan.source
        ):
            raise DomainError("CONFLICT", "Original completed weekly source differs", 409)
        return work, plan

    def _checked_days(
        self, db: Session, work: WeekRetentionWork, plan: DerivationRetentionPlan
    ) -> tuple[UUID, ...]:
        ids = DailyAggregateWorkRepository(db).days(work.request.id)
        if not 7 <= len(ids) <= 32:
            raise DomainError("CONFLICT", "Seven fixed daily sources are required", 409)
        bounds = calendar_boundaries(
            work.request.week, work.request.week + timedelta(days=6), plan.timezone
        )
        found = set()
        details = DayDetailRepository(db)
        for id in ids:
            receipt, header = details.completed(id), details.provenance(id)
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
                or receipt.retired_at > self._now()
            ):
                raise DomainError(
                    "CONFLICT", "Retained daily source differs from its original week", 409
                )
            found.add(header.query.start_at)
        if found != set(bounds[:-1]):
            raise DomainError("CONFLICT", "Daily sources do not cover all seven local dates", 409)
        return ids

    def verify_in_transaction(self, db: Session, work_id: UUID) -> VerifiedDailyAggregateWeek:
        work, plan = self._parent(db, work_id)
        if self._now() < plan.eligible_at(work.request.week):
            raise DomainError(
                "CONFLICT", "Current retention period protects these daily sources", 409
            )
        ids = self._checked_days(db, work, plan)
        aggregates = DailyAggregateRepository(db).get_with_receipts(plan.source.node_id, ids)
        if set(aggregates) != set(ids):
            raise DomainError(
                "CONFLICT", "Not every daily source has an explicit aggregate successor", 409
            )
        days = []
        for id in ids:
            aggregate, receipt = aggregates[id]
            original = DayDetailRepository(db).completed(id)
            if (
                original is None
                or receipt.day_retirement_fingerprint != original.fingerprint
                or receipt.eligible_at != plan.eligible_at(work.request.week)
                or receipt.work_id != work_id
                or receipt.work_fingerprint != work.request.fingerprint
                or receipt.scope_fingerprint != plan.fingerprint
            ):
                raise DomainError(
                    "CONFLICT", "Daily successor has a different maintenance scope", 409
                )
            days.append(
                DailyAggregateDayReference(
                    day=aggregate.buckets[0].local_period_start,
                    snapshot_id=id,
                    snapshot_fingerprint=aggregate.snapshot_fingerprint,
                    source_summary_fingerprint=aggregate.source_summary_fingerprint,
                    aggregate_fingerprint=aggregate.fingerprint,
                )
            )
        fields: dict[str, Any] = dict(
            work_id=work_id,
            work_fingerprint=work.request.fingerprint,
            report_fingerprint=work.request.report_fingerprint,
            plan=plan,
            week=work.request.week,
            days=tuple(sorted(days, key=lambda day: (day.day, str(day.snapshot_id)))),
        )
        draft = VerifiedDailyAggregateWeek.model_construct(**fields, fingerprint="0" * 64)
        return VerifiedDailyAggregateWeek(**fields, fingerprint=draft.content_fingerprint())


class DailyAggregateArtifactMaintenance(DailyAggregateVerifier):
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[DerivationRetentionPlan, ...],
        *,
        enabled: bool = False,
        clock: Callable[[], datetime] | None = None,
        wakeup: Callable[[Session, str], None] | None = None,
    ) -> None:
        super().__init__(sessions, plans, clock=clock)
        self.enabled, self.wakeup = enabled, wakeup

    @staticmethod
    def _begin(db: Session) -> None:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        transaction_budget(db, 1000, 2000, 10000)

    def discover(self) -> int:
        if not self.enabled:
            return 0
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            repo = DailyAggregateWorkRepository(db)
            ids = repo.undiscovered(tuple(self.plans))
            for id in ids:
                _, plan = self._parent(db, id)
                if repo.get(id) is None:
                    db.add(
                        DailyAggregateWorkRow(
                            work_id=str(id),
                            scope_fingerprint=plan.fingerprint,
                            canonical_scope=canonical_trace(plan),
                            state="ready",
                            failures=0,
                            retired_count=0,
                            net_removed_bytes=0,
                            created_at=now,
                            updated_at=now,
                            available_at=now,
                            reason=None,
                        )
                    )
            commit_owned_transaction(db)
            return len(ids)

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            value = DailyAggregateWorkRepository(db).next_due_at(tuple(self.plans))
            return utc(value) if value else None

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return DailyAggregateWorkRepository(db).failed_count(tuple(self.plans))

    def recent(self) -> tuple[dict[str, Any], ...]:
        if not self.enabled:
            return ()
        with self.sessions() as db:
            return DailyAggregateWorkRepository(db).recent(tuple(self.plans))

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError(
                "RETENTION_NOT_CONFIGURED", "Daily aggregate maintenance is paused", 503
            )
        now = self._now()
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Retry requires an aware progress timestamp")
        with self.sessions() as db:
            self._begin(db)
            row = DailyAggregateWorkRepository(db).get(work_id)
            work, plan = self._parent(db, work_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Daily aggregate work not found", 404)
            if (
                row.state not in {"waiting", "failed"}
                or row.scope_fingerprint != plan.fingerprint
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Daily aggregate progress changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = now, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor="system:lyra-maintenance",
                    action="lyra.daily_aggregates.retry_requested",
                    target=plan.source.node_id,
                    request_id="daily-aggregate-retention-" + str(work_id),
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
        try:
            with self.sessions() as db:
                self._begin(db)
                repo = DailyAggregateWorkRepository(db)
                row = repo.next(tuple(self.plans), now)
                if row is None:
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                selected, stamp = UUID(row.work_id), (utc(row.updated_at), row.retired_count)
                work, plan = self._parent(db, selected)
                if (
                    row.scope_fingerprint != plan.fingerprint
                    or row.canonical_scope != canonical_trace(plan)
                ):
                    raise DomainError("CONFLICT", "Daily aggregate maintenance scope changed", 409)
                if now < plan.eligible_at(work.request.week):
                    row.state, row.reason, row.updated_at = (
                        "waiting",
                        "WAITING_RETENTION_PERIOD",
                        now,
                    )
                    row.available_at = plan.eligible_at(work.request.week).astimezone(UTC)
                    commit_owned_transaction(db)
                    return {"state": "waiting", "retired": 0, "removed_bytes": 0}
                if row.retired_count == 0:
                    self._checked_days(db, work, plan)
                id = repo.candidate(selected)
                removed = 0
                if id is not None:
                    source = DailyUsageRollupRepository(db).get(plan.source.node_id, (id,)).get(id)
                    original = DayDetailRepository(db).completed(id)
                    if (
                        not isinstance(source, SavedCoverageRollup)
                        or original is None
                        or original.request.expected_rollup_fingerprint != source.fingerprint
                    ):
                        raise DomainError(
                            "CONFLICT",
                            "Daily rollup differs from its original retirement source",
                            409,
                        )
                    try:
                        aggregate = aggregate_daily_rollup(source)
                    except ValueError:
                        raise DomainError(
                            "CONFLICT", "Saved daily aggregate source is inconsistent", 409
                        ) from None
                    fields: dict[str, Any] = dict(
                        snapshot_id=id,
                        work_id=selected,
                        work_fingerprint=work.request.fingerprint,
                        scope_fingerprint=plan.fingerprint,
                        source_summary_fingerprint=source.fingerprint,
                        snapshot_fingerprint=source.snapshot_fingerprint,
                        day_retirement_fingerprint=original.fingerprint,
                        aggregate_fingerprint=aggregate.fingerprint,
                        original_body_bytes=len(canonical_trace(source).encode()),
                        aggregate_body_bytes=len(canonical_trace(aggregate).encode()),
                        eligible_at=plan.eligible_at(work.request.week),
                        retired_at=now,
                    )
                    draft = DailyAggregateRetirement.model_construct(**fields, fingerprint="0" * 64)
                    receipt = DailyAggregateRetirement(
                        **fields, fingerprint=draft.content_fingerprint()
                    )
                    DailyAggregateRepository(db).append(aggregate, receipt)
                    removed = aggregate_net_removed_bytes(receipt)
                    row.retired_count += 1
                    row.net_removed_bytes += removed
                row.failures, row.reason, row.updated_at = 0, None, now
                row.state = "ready" if id is not None else "completed"
                row.available_at = now if id is not None else None
                db.add(
                    AuditEntry(
                        id=str(uuid5(selected, "daily-aggregate/" + str(id))),
                        actor="system:lyra-maintenance",
                        action="lyra.daily_aggregates.retired",
                        target=plan.source.node_id,
                        request_id="daily-aggregate-retention-" + str(selected),
                        recorded_at=now,
                        changes={
                            "work_id": str(selected),
                            "retired": int(id is not None),
                            "net_removed_bytes": removed,
                            "completed": id is None,
                        },
                    )
                )
                commit_owned_transaction(db)
                return {
                    "state": row.state,
                    "retired": int(id is not None),
                    "removed_bytes": removed,
                }
        except (DomainError, DBAPIError) as error:
            reason = error.code if isinstance(error, DomainError) else database_failure(error)
            if selected is None or stamp is None:
                raise DomainError(
                    reason, "Daily aggregate maintenance is unavailable", 503
                ) from None
            with self.sessions() as db:
                self._begin(db)
                current = DailyAggregateWorkRepository(db).get(selected)
                if current is None or (utc(current.updated_at), current.retired_count) != stamp:
                    return {"state": "lost_claim", "retired": 0, "removed_bytes": 0}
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
                return {"state": current.state, "reason": reason, "retired": 0, "removed_bytes": 0}
