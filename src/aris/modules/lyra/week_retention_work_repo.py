"""Queries only for Lyra's scoped, recoverable maintenance work."""

import json
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow
from aris.modules.lyra.week_retention_work_schemas import (
    RETRYABLE_RETENTION_REASONS,
    RetentionStep,
    RetentionWorkClaim,
    RetryWeekRetention,
    ReviewChange,
    WeekRetentionRequest,
    WeekRetentionWork,
    waits_for_review,
)


def inconsistent_work() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Stored retention work is inconsistent", 503)


class RetentionWorkRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def decode(row: WeekRetentionWorkRow) -> WeekRetentionWork:
        try:
            request = WeekRetentionRequest.model_validate_json(row.canonical_request)
            if (
                str(request.id),
                str(request.plan_id),
                request.week,
                request.fingerprint,
                canonical_trace(request),
            ) != (row.id, row.plan_id, row.week, row.fingerprint, row.canonical_request):
                raise ValueError("retention work input differs")
            return WeekRetentionWork.model_validate(
                {
                    "request": request,
                    "state": row.state,
                    "stage": row.stage,
                    "attempts": row.attempts,
                    "consecutive_failures": row.consecutive_failures,
                    "created_at": utc(row.created_at),
                    "updated_at": utc(row.updated_at),
                    "available_at": utc(row.available_at) if row.available_at else None,
                    "lease_token": row.lease_token,
                    "lease_expires_at": utc(row.lease_expires_at) if row.lease_expires_at else None,
                    "reason": row.reason,
                    "detail": json.loads(row.canonical_detail),
                }
            )
        except (ValueError, TypeError, RecursionError):
            raise inconsistent_work() from None

    def get(self, id: UUID, *, for_update: bool = False) -> WeekRetentionWork | None:
        row = self.session.get(
            WeekRetentionWorkRow,
            str(id),
            populate_existing=True,
            with_for_update=True if for_update else None,
        )
        return self.decode(row) if row is not None else None

    def add(self, request: WeekRetentionRequest, now: datetime) -> WeekRetentionWork:
        row = WeekRetentionWorkRow
        insert = (
            pg_insert if self.session.get_bind().dialect.name == "postgresql" else sqlite_insert
        )
        self.session.execute(
            insert(row)
            .values(
                id=str(request.id),
                plan_id=str(request.plan_id),
                week=request.week,
                fingerprint=request.fingerprint,
                canonical_request=canonical_trace(request),
                state="ready",
                stage="verify",
                attempts=0,
                consecutive_failures=0,
                created_at=now,
                updated_at=now,
                available_at=now,
                lease_token=None,
                lease_expires_at=None,
                reason=None,
                canonical_detail="{}",
            )
            .on_conflict_do_nothing(index_elements=[row.plan_id, row.week])
        )
        stored = self.session.scalar(
            select(row).where(row.plan_id == str(request.plan_id), row.week == request.week)
        )
        if stored is None:
            raise inconsistent_work()
        result = self.decode(stored)
        if result.request != request:
            raise DomainError("CONFLICT", "Published retention work has different input", 409)
        return result

    def latest_week(self, plan_id: UUID) -> date | None:
        row = WeekRetentionWorkRow
        return self.session.scalar(select(func.max(row.week)).where(row.plan_id == str(plan_id)))

    def recent(self, plan_ids: tuple[UUID, ...], limit: int) -> tuple[WeekRetentionWork, ...]:
        row = WeekRetentionWorkRow
        return tuple(
            self.decode(value)
            for value in self.session.scalars(
                select(row)
                .where(row.plan_id.in_(tuple(map(str, plan_ids))))
                .order_by(row.week.desc(), row.updated_at.desc(), row.id)
                .limit(limit)
            )
        )

    def next_due_at(self, plan_ids: tuple[UUID, ...]) -> datetime | None:
        row = WeekRetentionWorkRow
        due = self.session.scalar(
            select(func.min(row.available_at)).where(
                row.plan_id.in_(tuple(map(str, plan_ids))),
                row.state.in_(("ready", "waiting", "running")),
            )
        )
        return utc(due) if due else None

    def review_source_changed(
        self, request: WeekRetentionRequest, change: ReviewChange, now: datetime
    ) -> bool:
        row = self.session.get(
            WeekRetentionWorkRow, str(request.id), with_for_update=True, populate_existing=True
        )
        if row is None:
            return False
        work = self.decode(row)
        if work.request != request:
            raise inconsistent_work()
        if work.state == "waiting" and waits_for_review(work.reason, work.detail, change):
            due = max(now, work.updated_at)
            if work.available_at is not None and work.available_at > due:
                row.available_at = due
                return True
        elif work.state == "running":
            # The planner can already have read the previous source outside its lease
            # transaction. Remember the change for this attempt's terminal cursor check.
            key = "review_" + change + "_attempt"
            if work.detail.get(key) != work.attempts:
                row.canonical_detail = json.dumps(
                    {**work.detail, key: work.attempts}, sort_keys=True, separators=(",", ":")
                )
                return True
        return False

    def wake_following_week(
        self, request: WeekRetentionRequest, plan_ids: tuple[UUID, ...], now: datetime
    ) -> None:
        row = WeekRetentionWorkRow
        # A finishing successor may still appear as running to this transaction.
        # Serialize with its final cursor check before deciding whether to wake it.
        successors = self.session.scalars(
            select(row)
            .where(
                row.plan_id.in_(tuple(map(str, plan_ids))),
                row.week == request.week + timedelta(weeks=1),
                row.state.in_(("waiting", "running")),
            )
            .order_by(row.plan_id)
            .with_for_update()
        )
        for successor in successors:
            work = self.decode(successor)
            if (
                work.request.source == request.source
                and work.state == "waiting"
                and work.stage == "payloads"
                and work.reason == "WAITING_EARLIER_WEEK"
                and work.available_at is not None
                and work.available_at > max(now, work.updated_at)
            ):
                successor.available_at = max(now, work.updated_at)

    def wake_waiting_prefix(self, work_id: UUID, now: datetime) -> None:
        """Caller has just completed the lease and still holds the work row."""
        row = WeekRetentionWorkRow
        self.session.execute(
            update(row)
            .where(
                row.id == str(work_id),
                row.state == "waiting",
                row.reason == "WAITING_EARLIER_WEEK",
                row.available_at > now,
            )
            .values(available_at=now)
        )

    def retry_failed(self, request: RetryWeekRetention, now: datetime) -> bool:
        row = WeekRetentionWorkRow
        changed = self.session.scalar(
            update(row)
            .where(
                row.id == str(request.work_id),
                row.state == "failed",
                row.reason.in_(RETRYABLE_RETENTION_REASONS),
                row.updated_at == request.expected_updated_at,
                row.attempts == request.expected_attempt,
                row.updated_at <= now,
            )
            .values(
                state="ready", reason=None, consecutive_failures=0, available_at=now, updated_at=now
            )
            .returning(row.id)
        )
        return changed is not None

    def claim(
        self, plan_ids: tuple[UUID, ...], now: datetime, expires: datetime, token: UUID
    ) -> RetentionWorkClaim | None:
        row = WeekRetentionWorkRow
        selected = self.session.scalar(
            select(row)
            .where(
                row.plan_id.in_(tuple(map(str, plan_ids))),
                row.state.in_(("ready", "waiting", "running")),
                row.available_at <= now,
            )
            .order_by(row.available_at, row.week, row.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if selected is None:
            return None
        before = self.decode(selected)
        if now < before.updated_at:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Retention clock moved backwards", 503)
        if before.attempts == 2147483647:
            selected.state, selected.reason = "failed", "ATTEMPTS_EXHAUSTED"
            selected.available_at = selected.lease_token = selected.lease_expires_at = None
            selected.updated_at = now
            self.session.flush()
            return None
        selected.state, selected.reason = "running", None
        selected.attempts += 1
        selected.updated_at = now
        selected.lease_token, selected.lease_expires_at = str(token), expires
        selected.available_at = expires
        self.session.flush()
        return RetentionWorkClaim(
            request=before.request,
            lease_token=token,
            expires_at=expires,
            attempt=selected.attempts,
            stage=before.stage,
            consecutive_failures=before.consecutive_failures,
        )

    def finish(
        self, claim: RetentionWorkClaim, result: RetentionStep, now: datetime, failures: int
    ) -> bool:
        row = WeekRetentionWorkRow
        due = None if result.state in {"completed", "failed"} else result.next_due_at or now
        id = self.session.scalar(
            update(row)
            .where(
                row.id == str(claim.request.id),
                row.state == "running",
                row.lease_token == str(claim.lease_token),
                row.lease_expires_at > now,
                row.lease_expires_at == claim.expires_at,
                row.attempts == claim.attempt,
            )
            .values(
                state=result.state,
                stage=result.stage,
                available_at=due,
                updated_at=now,
                lease_token=None,
                lease_expires_at=None,
                reason=result.reason,
                consecutive_failures=failures,
                canonical_detail=json.dumps(
                    result.detail, sort_keys=True, separators=(",", ":"), allow_nan=False
                ),
            )
            .returning(row.id)
        )
        return id is not None
