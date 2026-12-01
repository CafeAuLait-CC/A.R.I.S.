"""Retire bounded old artifacts only after the same week's source and detail exit."""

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
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.derivation_provenance import capture_derivation_provenance
from aris.modules.lyra.derivation_repo import UsageDerivationRepository
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementWorkRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.derivation_retirement_schemas import (
    DerivationRetentionPlan,
    DerivationRetirement,
    derivation_tombstone,
)
from aris.modules.lyra.derivation_retirement_work_repo import DerivationRetirementWorkRepository
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import PostedMeasurement
from aris.modules.lyra.stable_window_recording_repo import StableWindowRecordingRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork


class DerivationArtifactMaintenance:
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
            raise ValueError("Derivation retention requires explicit distinct reporting plans")
        self.sessions, self.enabled = sessions, enabled
        self.plans = {
            p.plan_id: DerivationRetentionPlan.model_validate(p.model_dump()) for p in plans
        }
        self.clock = clock or (lambda: datetime.now(UTC))
        self.wakeup = wakeup

    def _now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Derivation retention requires an aware clock")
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
            raise DomainError("PERMISSION_DENIED", "Derivation work is outside this worker", 403)
        if (
            work.state != "completed"
            or work.stage != "done"
            or work.request.definition_fingerprint != plan.definition_fingerprint
            or work.request.source != plan.source
            or work.detail.get("proof_day_index") != 7
        ):
            raise DomainError("CONFLICT", "Original week maintenance is incomplete or differs", 409)
        return work, plan

    @staticmethod
    def _checked_days(
        db: Session, work: WeekRetentionWork, plan: DerivationRetentionPlan
    ) -> tuple[datetime, datetime]:
        repo = DerivationRetirementWorkRepository(db)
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
            repo = DerivationRetirementWorkRepository(db)
            count = 0
            for id in repo.undiscovered(tuple(self.plans)):
                work, plan = self._parent(db, id)
                if repo.get(id) is None:
                    db.add(
                        DerivationRetirementWorkRow(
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
            value = DerivationRetirementWorkRepository(db).next_due_at(tuple(self.plans))
            return utc(value) if value else None

    def recent(self) -> tuple[dict[str, Any], ...]:
        if not self.enabled:
            return ()
        with self.sessions() as db:
            return DerivationRetirementWorkRepository(db).recent(tuple(self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return DerivationRetirementWorkRepository(db).failed_count(tuple(self.plans))

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Derivation retirement is paused", 503)
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Maintenance retry requires an aware progress timestamp")
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            row = DerivationRetirementWorkRepository(db).get(work_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Derivation maintenance not found", 404)
            work, plan = self._parent(db, work_id)
            if (
                row.scope_fingerprint != plan.fingerprint
                or row.state not in {"waiting", "failed"}
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Derivation maintenance progress changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = now, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor="system:lyra-maintenance",
                    action="lyra.derivation_artifacts.retry_requested",
                    target=plan.source.node_id,
                    request_id="derivation-retention-" + str(work_id),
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
                repo = DerivationRetirementWorkRepository(db)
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
                    raise DomainError("CONFLICT", "Derivation retention scope changed", 409)
                if now < plan.eligible_at(work.request.week):
                    row.state = "waiting"
                    row.available_at = plan.eligible_at(work.request.week)
                    row.reason, row.updated_at = "WAITING_RETENTION_PERIOD", now
                    commit_owned_transaction(db)
                    return {"state": "waiting", "retired": 0, "removed_bytes": 0}
                start, end = self._checked_days(db, work, plan)
                # Keep the full preceding/following short-gap context at the week boundary.
                before = end - timedelta(seconds=60)
                # Raw packets already exited under the completed parent work. Only immutable
                # artifacts expire here; the progress row and original operation locks suffice.
                count = removed = consumed = 0
                candidates = repo.candidates(
                    plan.source.node_id,
                    start,
                    before,
                    utc(row.after_as_of) if row.after_as_of else None,
                    row.after_id,
                    created_before=work.updated_at,
                )
                batch = []
                for candidate in candidates:
                    length = candidate[2]
                    if consumed + length > 8 * 1024 * 1024:
                        break
                    consumed += length
                    batch.append(candidate)
                ledger = UsageLedgerRepository(db)
                derivations = UsageDerivationRepository(db)
                for derivation, operation, _ in batch:
                    ledger.lock("operation", operation)
                    derivations.lock(UUID(derivation))
                bulk = bool(batch) and consumed <= 1536 * 1024
                stored_batch = (
                    derivations.get_many(tuple(UUID(item[0]) for item in batch)) if bulk else {}
                )
                evidence_batch = {}
                if bulk:
                    try:
                        evidence_batch = StableWindowRecordingRepository().evidence_for_operations(
                            db, tuple(UUID(item[1]) for item in batch)
                        )
                    except DomainError as error:
                        if error.code != "USAGE_SOURCE_TOO_LARGE":
                            raise
                        bulk = False
                entries = (
                    ledger.entries(
                        tuple(
                            dict.fromkeys(
                                evidence.recording.ledger.entries[0]
                                for evidence in evidence_batch.values()
                            )
                        )
                    )
                    if bulk
                    else {}
                )
                retiring = []
                for derivation, operation, length in batch:
                    stored = (
                        stored_batch.get(UUID(derivation))
                        if bulk
                        else derivations.get(UUID(derivation))
                    )
                    evidence = (
                        evidence_batch.get(UUID(operation))
                        if bulk
                        else (
                            StableWindowRecordingRepository().evidence_for_operation(
                                db, UUID(operation)
                            )
                        )
                    )
                    if stored is None or evidence is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Original stable evidence is missing", 503
                        )
                    p = capture_derivation_provenance(stored)
                    entry = (
                        entries.get(evidence.recording.ledger.entries[0])
                        if bulk
                        else ledger.entry(evidence.recording.ledger.entries[0])
                    )
                    measurement = (
                        entry.details.measurement
                        if entry is not None and isinstance(entry.details, PostedMeasurement)
                        else None
                    )
                    if (
                        p.node_id != plan.source.node_id
                        or p.agent_id != plan.source.agent_id
                        or p.last_source_at >= before
                        or not start <= p.as_of < before
                        or entry is None
                        or measurement is None
                        or measurement.source_derivation_id != p.id
                        or not start <= measurement.start_at < measurement.end_at < before
                    ):
                        raise DomainError(
                            "CONFLICT", "Derivation crosses its retained boundary", 409
                        )
                    values: dict[str, Any] = dict(
                        work_id=selected,
                        work_fingerprint=work.request.fingerprint,
                        week=work.request.week,
                        timezone=plan.timezone,
                        keep_complete_weeks=plan.keep_complete_weeks,
                        provenance=p,
                        recording=evidence.recording,
                        entry_fingerprint=entry.fingerprint,
                        retired_at=now,
                        original_canonical_bytes=length,
                    )
                    unchecked = DerivationRetirement.model_construct(**values, fingerprint="0" * 64)
                    value = DerivationRetirement(
                        **values, fingerprint=unchecked.content_fingerprint()
                    )
                    saving = (
                        length
                        - 4
                        - len(derivation_tombstone(value).encode())
                        - len(canonical_trace(value).encode())
                    )
                    row.after_as_of, row.after_id = p.as_of, str(p.id)
                    if saving <= 0:
                        row.skipped_count += 1
                        continue
                    retiring.append(value)
                    count += 1
                    removed += saving
                if retiring:
                    DerivationRetirementRepository(db).append_many(tuple(retiring))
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
                                "derivation-batch/"
                                + str(row.after_id)
                                + ("/done" if not candidates else ""),
                            )
                        ),
                        actor="system:lyra-maintenance",
                        action="lyra.derivation_artifacts.retired",
                        target=plan.source.node_id,
                        request_id="derivation-retention-" + str(selected),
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
                raise DomainError(reason, "Derivation maintenance is unavailable", 503) from None
            with self.sessions() as db:
                self._begin(db)
                current = DerivationRetirementWorkRepository(db).get(selected)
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
