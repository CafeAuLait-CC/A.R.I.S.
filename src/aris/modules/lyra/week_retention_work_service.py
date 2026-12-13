"""Lease one finite maintenance action, then persist its independently verified outcome."""

from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from logging import getLogger
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.retention_progress_repo import RetentionProgressRepository
from aris.modules.lyra.retention_progress_schemas import (
    MaintenanceGroup,
    RetentionMaintenanceGroup,
    WeekRetentionProgress,
)
from aris.modules.lyra.retention_repo import RecordingRegistrationBusy
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.week_retention_work_schemas import (
    REVIEW_WAIT_REASONS,
    RetentionStep,
    RetentionWorkClaim,
    RetentionWorkTick,
    RetryWeekRetention,
    ReviewChange,
    WeekRetentionRequest,
    WeekRetentionWork,
    waits_for_review,
)
from aris.modules.vega.archive_guard_service import ArchiveSourceBusy
from aris.modules.vega.usage_archive_service import VegaUsageArchive

SOURCE_WAITS = frozenset({"WAITING_RECORDING_REGISTRATION", "WAITING_SOURCE_READERS"})


class RetentionStepHandler(Protocol):
    def __call__(self, request: WeekRetentionRequest) -> RetentionStep: ...


class WeekRetentionWorkService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plan_ids: tuple[UUID, ...],
        *,
        enabled: bool = False,
        lease_seconds: int = 600,
        retry_seconds: int = 60,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not 1 <= len(plan_ids) <= 8 or len(set(plan_ids)) != len(plan_ids):
            raise ValueError("Retention work requires explicit unique plans")
        if type(lease_seconds) is not int or not 60 <= lease_seconds <= 1800:
            raise ValueError("Retention work lease must be 60 to 1800 seconds")
        if type(retry_seconds) is not int or not 1 <= retry_seconds <= 3600:
            raise ValueError("Retention work retry must be 1 to 3600 seconds")
        self.sessions, self.plan_ids, self.enabled = sessions, plan_ids, enabled
        self.lease_seconds, self.retry_seconds = lease_seconds, retry_seconds
        self.clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("Retention work clock requires a timezone")
        return now.astimezone(UTC)

    def _active(self) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Weekly retirement is paused", 503)

    def _begin(self, db: Session, *, write: bool = False) -> None:
        if write and db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        elif not write and db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
        transaction_budget(db, 100, 1000, 5000)

    @staticmethod
    def _database_failure(error: DBAPIError) -> DomainError:
        return DomainError(database_failure(error), "Retention work database is unavailable", 503)

    def register(self, request: WeekRetentionRequest) -> WeekRetentionWork:
        self._active()
        request = WeekRetentionRequest.model_validate(request.model_dump(mode="json"))
        if request.plan_id not in self.plan_ids:
            raise DomainError("PERMISSION_DENIED", "Retention plan is outside this worker", 403)
        try:
            with self.sessions() as db:
                self._begin(db, write=True)
                result = RetentionWorkRepository(db).add(request, self._now())
                commit_owned_transaction(db)
                return result
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def latest_week(self, plan_id: UUID) -> date | None:
        if plan_id not in self.plan_ids:
            raise DomainError("PERMISSION_DENIED", "Retention plan is outside this worker", 403)
        try:
            with self.sessions() as db:
                self._begin(db)
                return RetentionWorkRepository(db).latest_week(plan_id)
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def next_due_at(self) -> datetime | None:
        try:
            with self.sessions() as db:
                self._begin(db)
                return RetentionWorkRepository(db).next_due_at(self.plan_ids)
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def recent(self, *, limit: int = 8) -> tuple[WeekRetentionWork, ...]:
        if type(limit) is not int or not 1 <= limit <= 8:
            raise ValueError("Retention status requires at most eight recent work items")
        try:
            with self.sessions() as db:
                self._begin(db)
                return RetentionWorkRepository(db).recent(self.plan_ids, limit)
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def recent_progress(self, *, limit: int = 8) -> tuple[WeekRetentionProgress, ...]:
        """Read parent and saved children from one snapshot, without claiming worker health."""
        if type(limit) is not int or not 1 <= limit <= 8:
            raise ValueError("Retention status requires at most eight recent work items")
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                self._begin(db)
                parents = RetentionWorkRepository(db).recent(self.plan_ids, limit)
                if not parents:
                    return ()
                tasks = RetentionProgressRepository(db).saved_tasks(
                    tuple(p.request.id for p in parents)
                )
                if len(tasks) > 80:
                    raise ValueError("Saved maintenance inventory exceeds its bounded parents")
                grouped = defaultdict(list)
                for task in tasks:
                    if task["state"] not in {"ready", "running", "waiting", "failed", "completed"}:
                        raise ValueError("Unknown persisted maintenance state")
                    grouped[(task["work_id"], task["group"])].append(task)
                result = []
                groups: tuple[MaintenanceGroup, ...] = (
                    "usage_details",
                    "sampling_analysis",
                    "processing_details",
                )
                for parent in parents:
                    summaries = []
                    for group in groups:
                        rows = grouped.get((str(parent.request.id), group), [])
                        if not rows:
                            continue
                        counts = Counter(r["state"] for r in rows)
                        due = [
                            utc(r["available_at"])
                            for r in rows
                            if r["state"] in {"ready", "running", "waiting"}
                            and r["available_at"] is not None
                        ]
                        summaries.append(
                            RetentionMaintenanceGroup(
                                group=group,
                                total_tasks=len(rows),
                                completed_tasks=counts["completed"],
                                active_tasks=counts["ready"] + counts["running"],
                                waiting_tasks=counts["waiting"],
                                failed_tasks=counts["failed"],
                                updated_at=max(utc(r["updated_at"]) for r in rows),
                                next_due_at=min(due, default=None),
                            )
                        )
                    result.append(WeekRetentionProgress(work=parent, maintenance=tuple(summaries)))
                return tuple(result)
        except DBAPIError as error:
            raise self._database_failure(error) from None
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored maintenance progress is unavailable", 503
            ) from None

    def exact(self, id: UUID) -> WeekRetentionWork:
        try:
            with self.sessions() as db:
                self._begin(db)
                stored = RetentionWorkRepository(db).get(id)
                if stored is None or stored.request.plan_id not in self.plan_ids:
                    raise DomainError("NOT_FOUND", "Retention work is unavailable", 404)
                return stored
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def review_source_changed_in_transaction(
        self, db: Session, request: WeekRetentionRequest, change: ReviewChange
    ) -> bool:
        self._active()
        if request.plan_id not in self.plan_ids:
            raise DomainError("PERMISSION_DENIED", "Retention plan is outside this worker", 403)
        return RetentionWorkRepository(db).review_source_changed(request, change, self._now())

    def retry_in_transaction(
        self, db: Session, actor: ActorContext, request: RetryWeekRetention
    ) -> WeekRetentionWork:
        self._active()
        request = RetryWeekRetention.model_validate(request.model_dump(mode="json"))
        repo = RetentionWorkRepository(db)
        previous = repo.get(request.work_id)
        if previous is None or previous.request.plan_id not in self.plan_ids:
            raise DomainError("NOT_FOUND", "Retention work is unavailable", 404)
        if (previous.request.source.node_id, previous.request.week) != (
            request.node_id,
            request.week,
        ) or not repo.retry_failed(request, self._now()):
            raise DomainError("CONFLICT", "Cleanup status changed; refresh before retrying", 409)
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(actor.actor_id),
                action="lyra.retention.retry_requested",
                target=request.node_id,
                request_id=actor.request_id,
                recorded_at=self._now(),
                changes={
                    "work_id": str(request.work_id),
                    "previous_reason": previous.reason,
                    "preserved_attempts": previous.attempts,
                    "week": str(request.week),
                },
            )
        )
        db.flush()
        current = repo.get(request.work_id)
        if current is None:
            raise DomainError("CONFLICT", "Retention work disappeared", 409)
        return current

    def claim(self) -> RetentionWorkClaim | None:
        self._active()
        now = self._now()
        try:
            with self.sessions() as db:
                self._begin(db, write=True)
                claim = RetentionWorkRepository(db).claim(
                    self.plan_ids, now, now + timedelta(seconds=self.lease_seconds), uuid4()
                )
                commit_owned_transaction(db)
                return claim
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def finish(
        self, claim: RetentionWorkClaim, outcome: RetentionStep, *, failures: int = 0
    ) -> bool:
        self._active()
        claim = RetentionWorkClaim.model_validate(claim.model_dump(mode="json"))
        outcome = RetentionStep.model_validate(outcome.model_dump(mode="json"))
        if claim.request.plan_id not in self.plan_ids or not 0 <= failures <= 3:
            raise DomainError("PERMISSION_DENIED", "Retention claim is outside this worker", 403)
        now = self._now()
        if outcome.next_due_at is not None and outcome.next_due_at < now:
            outcome = outcome.model_copy(update={"next_due_at": now})
        try:
            with self.sessions() as db:
                self._begin(db, write=True)
                repo = RetentionWorkRepository(db)
                previous = repo.get(claim.request.id, for_update=True)
                if previous is None or previous.request != claim.request:
                    raise DomainError("CONFLICT", "Retention claim input differs", 409)
                if failures or outcome.reason in SOURCE_WAITS:
                    # Failed or busy handlers have no new committed cursor. Keep the
                    # last successful progress without recounting it in the tick.
                    outcome = outcome.model_copy(update={"detail": previous.detail})
                detail = dict(outcome.detail)
                for change in REVIEW_WAIT_REASONS:
                    key = f"review_{change}_attempt"
                    if (
                        not failures
                        and previous.detail.get(key) == claim.attempt
                        and waits_for_review(outcome.reason, detail, change)
                    ):
                        outcome = outcome.model_copy(update={"next_due_at": now})
                    detail.pop(key, None)
                outcome = outcome.model_copy(update={"detail": detail})
                saved = repo.finish(claim, outcome, now, failures)
                if not saved:
                    return False
                seq = outcome.detail.get("earlier_week_seq")
                if outcome.reason == "WAITING_EARLIER_WEEK" and type(seq) is int and seq > 0:
                    # The lease update holds this row until commit. If the preceding
                    # source retirement committed before it, catch that change here.
                    archive = VegaUsageArchive(self.sessions)
                    state = archive.retention_state_in_transaction(db, claim.request.source)
                    if state.retired_through_seq >= seq:
                        repo.wake_waiting_prefix(claim.request.id, now)
                if not failures and (
                    outcome.state,
                    outcome.stage,
                    outcome.detail.get("action"),
                ) in (
                    ("ready", "details", "verified_week_source_complete"),
                    ("completed", "done", "verified_week_payloads_and_receipts_complete"),
                ):
                    repo.wake_following_week(claim.request, self.plan_ids, now)
                if outcome.stage != claim.stage or outcome.state in {"completed", "failed"}:
                    db.add(
                        AuditEntry(
                            id=str(uuid4()),
                            actor="system:lyra-maintenance",
                            action="lyra.retention.work_progressed",
                            target=claim.request.source.node_id,
                            request_id="retention-work-" + str(claim.request.id),
                            recorded_at=now,
                            changes={
                                "work_id": str(claim.request.id),
                                "stage": outcome.stage,
                                "state": outcome.state,
                                "reason": outcome.reason,
                            },
                        )
                    )
                commit_owned_transaction(db)
                return True
        except DBAPIError as error:
            raise self._database_failure(error) from None

    def run_once(self, handler: RetentionStepHandler) -> RetentionWorkTick:
        claim = self.claim()
        if claim is None:
            return RetentionWorkTick(state="idle", next_due_at=self.next_due_at())
        failures = 0
        try:
            result = handler(claim.request)
            result = RetentionStep.model_validate(result.model_dump(mode="json"))
        except (RecordingRegistrationBusy, ArchiveSourceBusy) as busy:
            # A live reader or registrar owns the boundary. Yield without spending
            # the database-failure budget or replacing the last committed cursor.
            failures = claim.consecutive_failures
            result = RetentionStep(
                state="waiting",
                stage=claim.stage,
                next_due_at=self._now() + timedelta(seconds=min(5, self.retry_seconds)),
                reason="WAITING_RECORDING_REGISTRATION"
                if isinstance(busy, RecordingRegistrationBusy)
                else "WAITING_SOURCE_READERS",
            )
        except (DomainError, SQLAlchemyError) as error:
            database_error = error if isinstance(error, DBAPIError) else error.__context__
            getLogger(__name__).warning(
                "Weekly cleanup failed node=%s week=%s stage=%s code=%s database_state=%s",
                claim.request.source.node_id,
                claim.request.week,
                claim.stage,
                error.code if isinstance(error, DomainError) else "DEPENDENCY_UNAVAILABLE",
                getattr(getattr(database_error, "orig", None), "sqlstate", None),
            )
            failures = min(3, claim.consecutive_failures + 1)
            retry = isinstance(error, SQLAlchemyError) or error.status >= 500
            waiting = retry and failures < 3
            result = RetentionStep(
                state="waiting" if waiting else "failed",
                stage=claim.stage,
                next_due_at=self._now() + timedelta(seconds=self.retry_seconds)
                if waiting
                else None,
                reason=error.code if isinstance(error, DomainError) else "DEPENDENCY_UNAVAILABLE",
            )
        if not self.finish(claim, result, failures=failures):
            return RetentionWorkTick(
                state="lost_claim", work_id=claim.request.id, stage=claim.stage
            )
        return RetentionWorkTick(
            state=result.state,
            work_id=claim.request.id,
            stage=result.stage,
            reason=result.reason,
            detail=result.detail,
            next_due_at=self.next_due_at(),
        )
