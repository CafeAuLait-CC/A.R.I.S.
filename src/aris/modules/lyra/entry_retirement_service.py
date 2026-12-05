"""Retire bounded old artifacts only after the same week's source and detail exit."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementWorkRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.derivation_retirement_schemas import (
    DerivationRetentionPlan,
)
from aris.modules.lyra.entry_retirement_models import LedgerEntryRetirementWorkRow
from aris.modules.lyra.entry_retirement_repo import LedgerEntryRetirementRepository
from aris.modules.lyra.entry_retirement_schemas import (
    LedgerEntryRetirement,
    entry_removed_body_bytes,
)
from aris.modules.lyra.entry_retirement_work_repo import LedgerEntryRetirementWorkRepository
from aris.modules.lyra.ledger_entry_provenance import assess_entry_index_reuse
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import PostedMeasurement, canonical_ledger
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork


class LedgerEntryArtifactMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[DerivationRetentionPlan, ...],
        *,
        enabled: bool = False,
        clock: Callable[[], datetime] | None = None,
        wakeup: Callable[[Session, str], None] | None = None,
    ) -> None:
        if not 1 <= len(plans) <= 8 or len({p.plan_id for p in plans}) != len(plans):
            raise ValueError("Ledger entry retention requires explicit distinct reporting plans")
        self.sessions, self.enabled = sessions, enabled
        self.plans = {
            p.plan_id: DerivationRetentionPlan.model_validate(p.model_dump()) for p in plans
        }
        self.clock = clock or (lambda: datetime.now(UTC))
        self.wakeup = wakeup

    def _now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Ledger entry retention requires an aware clock")
        return value.astimezone(UTC)

    @staticmethod
    def _begin(db: Session) -> None:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        transaction_budget(db, 1000, 2000, 10000)

    def _parent(self, db: Session, id: UUID) -> tuple[WeekRetentionWork, DerivationRetentionPlan]:
        # Completed source work is immutable; do not invert the progress-row lock order.
        work = RetentionWorkRepository(db).get(id)
        plan = self.plans.get(work.request.plan_id) if work else None
        if work is None or plan is None:
            raise DomainError("PERMISSION_DENIED", "Ledger entry work is outside this worker", 403)
        if (
            work.state != "completed"
            or work.stage != "done"
            or work.request.definition_fingerprint != plan.definition_fingerprint
            or work.request.source != plan.source
            or work.detail.get("proof_day_index") != 7
        ):
            raise DomainError("CONFLICT", "Original week maintenance is incomplete or differs", 409)
        prior = db.scalar(
            select(DerivationRetirementWorkRow).where(
                DerivationRetirementWorkRow.work_id == str(id)
            )
        )
        if (
            prior is None
            or prior.state != "completed"
            or prior.scope_fingerprint != plan.fingerprint
        ):
            raise DomainError(
                "CONFLICT", "Original derivation retirement is incomplete or differs", 409
            )
        return work, plan

    @staticmethod
    def _checked_days(
        db: Session, work: WeekRetentionWork, plan: DerivationRetentionPlan
    ) -> tuple[datetime, datetime]:
        repo = LedgerEntryRetirementWorkRepository(db)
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
            repo = LedgerEntryRetirementWorkRepository(db)
            count = 0
            for id in repo.undiscovered(tuple(self.plans)):
                work, plan = self._parent(db, id)
                if repo.get(id) is None:
                    db.add(
                        LedgerEntryRetirementWorkRow(
                            work_id=str(work.request.id),
                            scope_fingerprint=plan.fingerprint,
                            state="ready",
                            failures=0,
                            retired_count=0,
                            removed_bytes=0,
                            skipped_count=0,
                            after_as_of=None,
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
            value = LedgerEntryRetirementWorkRepository(db).next_due_at(tuple(self.plans))
            return utc(value) if value else None

    def recent(self) -> tuple[dict[str, Any], ...]:
        if not self.enabled:
            return ()
        with self.sessions() as db:
            return LedgerEntryRetirementWorkRepository(db).recent(tuple(self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return LedgerEntryRetirementWorkRepository(db).failed_count(tuple(self.plans))

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Ledger entry retirement is paused", 503)
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Maintenance retry requires an aware progress timestamp")
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            row = LedgerEntryRetirementWorkRepository(db).get(work_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Ledger entry maintenance not found", 404)
            work, plan = self._parent(db, work_id)
            if (
                row.scope_fingerprint != plan.fingerprint
                or row.state not in {"waiting", "failed"}
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Ledger entry maintenance progress changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = now, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor="system:lyra-maintenance",
                    action="lyra.ledger_entry_artifacts.retry_requested",
                    target=plan.source.node_id,
                    request_id="ledger-entry-retention-" + str(work_id),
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
                repo = LedgerEntryRetirementWorkRepository(db)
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
                    raise DomainError("CONFLICT", "Ledger entry retention scope changed", 409)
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
                candidates = repo.candidates(
                    selected, utc(row.after_as_of) if row.after_as_of else None, row.after_id
                )
                batch, consumed = [], 0
                for item in candidates:
                    if item[2] > 262144:
                        raise DomainError(
                            "USAGE_SOURCE_TOO_LARGE",
                            "Operation source exceeds the batch budget",
                            503,
                        )
                    if consumed + item[2] > 262144:
                        break
                    consumed += item[2]
                    batch.append(item)
                caps = DerivationRetirementRepository(db).get_many(tuple(item[1] for item in batch))
                ledger = UsageLedgerRepository(db)
                # Normal posting and reversal serialize their chain writes on
                # the same node lock; no operation/derivation locks are held here.
                ledger.lock("node", plan.source.node_id)
                entries = ledger.entries(tuple(item[0] for item in batch))
                segments = LedgerSegmentRepository(db).covering_many(
                    plan.source.node_id,
                    tuple(entry.revision for entry in entries.values()),
                    max_bytes=524288 - consumed,
                )
                retiring = []
                count = removed = 0
                for entry_id, derivation_id, _, source_as_of in batch:
                    cap, entry = caps.get(derivation_id), entries.get(entry_id)
                    if (
                        cap is None
                        or entry is None
                        or not isinstance(entry.details, PostedMeasurement)
                        or cap.work_id != selected
                        or cap.work_fingerprint != work.request.fingerprint
                        or cap.provenance.node_id != plan.source.node_id
                        or cap.provenance.agent_id != plan.source.agent_id
                        or not start <= cap.provenance.as_of < end - timedelta(seconds=60)
                        or not start
                        <= entry.details.measurement.start_at
                        < entry.details.measurement.end_at
                        < end
                        or cap.retired_at > now
                        or entry.recorded_at > work.updated_at
                    ):
                        raise DomainError(
                            "CONFLICT", "Ledger entry differs from retained original success", 409
                        )
                    matches = [
                        (segment, point)
                        for segment in segments
                        for point in segment.entries
                        if point.entry_id == entry.id
                    ]
                    if len(matches) != 1:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE",
                            "Original verified ledger index is missing",
                            503,
                        )
                    segment, point = matches[0]
                    try:
                        reuse = assess_entry_index_reuse(entry, point, cap)
                    except ValueError:
                        raise DomainError(
                            "CONFLICT", "Ledger entry differs from retained original success", 409
                        ) from None
                    values: dict[str, Any] = dict(
                        entry_id=entry_id,
                        work_id=selected,
                        derivation_id=derivation_id,
                        derivation_retirement_fingerprint=cap.fingerprint,
                        segment_id=segment.request.id,
                        segment_fingerprint=segment.fingerprint,
                        posting_configuration_fingerprint=reuse.posting_configuration_fingerprint,
                        original_request_id=entry.request_id,
                        retired_at=now,
                        original_body_bytes=reuse.original_body_bytes,
                    )
                    unchecked = LedgerEntryRetirement.model_construct(
                        **values, fingerprint="0" * 64
                    )
                    value = LedgerEntryRetirement(
                        **values, fingerprint=unchecked.content_fingerprint()
                    )
                    saving = entry_removed_body_bytes(value)
                    row.after_as_of, row.after_id = source_as_of, str(entry_id)
                    # Conservatively require savings even if this is the first
                    # use of the shared configuration. The exact total below
                    # subtracts that configuration only when newly inserted.
                    if saving <= len(canonical_ledger(entry.details.configuration).encode()):
                        row.skipped_count += 1
                        continue
                    retiring.append((value, entry.details.configuration))
                    count += 1
                    removed += saving
                if retiring:
                    removed -= LedgerEntryRetirementRepository(db).append_many(tuple(retiring))
                row.retired_count += count
                row.removed_bytes += removed
                row.failures, row.reason, row.updated_at = 0, None, now
                row.state = "ready" if candidates else "completed"
                row.available_at = now if candidates else None
                db.add(
                    AuditEntry(
                        id=str(
                            uuid5(
                                selected,
                                "ledger-entry-batch/"
                                + str(row.after_id)
                                + ("/done" if not candidates else ""),
                            )
                        ),
                        actor="system:lyra-maintenance",
                        action="lyra.ledger_entry_artifacts.retired",
                        target=plan.source.node_id,
                        request_id="ledger-entry-retention-" + str(selected),
                        recorded_at=now,
                        changes={
                            "work_id": str(selected),
                            "retired": count,
                            "removed_bytes": removed,
                            "completed": not candidates,
                        },
                    )
                )
                commit_owned_transaction(db)
                return {"state": row.state, "retired": count, "removed_bytes": removed}
        except (DomainError, DBAPIError) as error:
            reason = error.code if isinstance(error, DomainError) else database_failure(error)
            if selected is None or stamp is None:
                raise DomainError(reason, "Ledger entry maintenance is unavailable", 503) from None
            with self.sessions() as db:
                self._begin(db)
                current = LedgerEntryRetirementWorkRepository(db).get(selected)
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
