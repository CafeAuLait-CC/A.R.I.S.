"""Plugin-owned queries; all state transitions are owned by subscription services."""

import hashlib
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from aris.core.contracts import DomainError
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_schemas import SubscriptionQuery, SubscriptionResultsQuery


class ReadSubscriptionRepository:
    def __init__(self, db: Session, namespace: str) -> None:
        self.db, self.namespace = db, namespace

    def lock_owner(self, owner: UUID) -> None:
        if self.db.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(
                    (
                        "aris.plugins.read-subscription\x00" + self.namespace + "/" + str(owner)
                    ).encode()
                ).digest()[:8],
                signed=True,
            )
            self.db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def get(self, id: UUID, *, lock: bool = False) -> ReadSubscriptionRow | None:
        statement = select(ReadSubscriptionRow).where(
            ReadSubscriptionRow.id == str(id), ReadSubscriptionRow.namespace == self.namespace
        )
        if lock:
            statement = statement.with_for_update()
        return self.db.scalar(statement.execution_options(populate_existing=True))

    def active_count(self, owner: UUID) -> int:
        return (
            self.db.scalar(
                select(func.count())
                .select_from(ReadSubscriptionRow)
                .where(
                    ReadSubscriptionRow.namespace == self.namespace,
                    ReadSubscriptionRow.owner_id == str(owner),
                    ReadSubscriptionRow.state.in_(("active", "paused")),
                )
            )
            or 0
        )

    def list(self, owner: UUID, query: SubscriptionQuery) -> tuple[ReadSubscriptionRow, ...]:
        row = ReadSubscriptionRow
        statement = select(row).where(row.namespace == self.namespace, row.owner_id == str(owner))
        statement = statement.where(
            row.state.in_(("active", "paused"))
            if query.state == "current"
            else row.state.in_(("stopped", "completed"))
        )
        if query.before is not None:
            cursor = self.get(query.before)
            if cursor is None or cursor.owner_id != str(owner):
                raise DomainError("NOT_FOUND", "Subscription page is unavailable", 404)
            statement = statement.where(
                or_(
                    row.created_at < cursor.created_at,
                    and_(row.created_at == cursor.created_at, row.id < cursor.id),
                )
            )
        return tuple(
            self.db.scalars(
                statement.order_by(row.created_at.desc(), row.id.desc()).limit(query.limit + 1)
            )
        )

    def run(self, id: UUID, *, lock: bool = False) -> ReadSubscriptionRunRow | None:
        statement = (
            select(ReadSubscriptionRunRow)
            .join(ReadSubscriptionRow)
            .where(
                ReadSubscriptionRunRow.id == str(id),
                ReadSubscriptionRow.namespace == self.namespace,
            )
        )
        if lock:
            statement = statement.with_for_update(of=ReadSubscriptionRunRow)
        return self.db.scalar(statement.execution_options(populate_existing=True))

    def notice(self, event: UUID, owner: UUID) -> ReadSubscriptionRunRow | None:
        return self.db.scalar(
            select(ReadSubscriptionRunRow)
            .join(ReadSubscriptionRow)
            .where(
                ReadSubscriptionRunRow.notice_event_id == str(event),
                ReadSubscriptionRow.namespace == self.namespace,
                ReadSubscriptionRow.owner_id == str(owner),
            )
            .execution_options(populate_existing=True)
        )

    def runs(self, ids: tuple[UUID, ...], owner: UUID) -> dict[str, ReadSubscriptionRunRow]:
        if len(ids) > 20:
            raise ValueError("Subscription pages contain at most twenty runs")
        if not ids:
            return {}
        rows = self.db.scalars(
            select(ReadSubscriptionRunRow)
            .join(ReadSubscriptionRow)
            .where(
                ReadSubscriptionRow.namespace == self.namespace,
                ReadSubscriptionRow.owner_id == str(owner),
                ReadSubscriptionRunRow.id.in_(tuple(str(id) for id in ids)),
            )
        )
        return {row.id: row for row in rows}

    def cancel_pending(self, id: UUID, now: datetime) -> None:
        self.db.execute(
            update(ReadSubscriptionRunRow)
            .where(
                ReadSubscriptionRunRow.subscription_id == str(id),
                ReadSubscriptionRunRow.state.in_(("pending", "running", "retry")),
            )
            .values(
                state="cancelled",
                version=ReadSubscriptionRunRow.version + 1,
                lease_token=None,
                lease_expires_at=None,
                reason="SUBSCRIPTION_STOPPED",
                updated_at=now,
            )
        )

    def recent_quota_notices(self, owner: UUID, id: UUID) -> tuple[ReadSubscriptionRunRow, ...]:
        # At most one scheduled read per local day. Include both edges of the week,
        # an overlap for late reads and a time-zone transition, in either finish order.
        row = ReadSubscriptionRunRow
        return tuple(
            self.db.scalars(
                select(row)
                .join(ReadSubscriptionRow)
                .where(
                    ReadSubscriptionRow.namespace == self.namespace,
                    ReadSubscriptionRow.owner_id == str(owner),
                    row.subscription_id == str(id),
                    row.state == "ready",
                    row.reason.is_(None),
                )
                .order_by(row.ordinal.desc())
                .limit(12)
            )
        )

    def history(
        self, owner: UUID, query: SubscriptionResultsQuery
    ) -> tuple[ReadSubscriptionRunRow, ...]:
        row = ReadSubscriptionRunRow
        statement = (
            select(row)
            .join(ReadSubscriptionRow)
            .where(
                ReadSubscriptionRow.namespace == self.namespace,
                ReadSubscriptionRow.owner_id == str(owner),
                row.subscription_id == str(query.id),
            )
        )
        if query.before_ordinal is not None:
            statement = statement.where(row.ordinal < query.before_ordinal)
        return tuple(self.db.scalars(statement.order_by(row.ordinal.desc()).limit(query.limit + 1)))

    @staticmethod
    def _eligible(now: datetime) -> ColumnElement[bool]:
        row = ReadSubscriptionRunRow
        return or_(
            and_(row.state.in_(("pending", "retry")), row.available_at <= now),
            and_(row.state == "running", row.lease_expires_at <= now),
        )

    def next_candidate(self, now: datetime) -> ReadSubscriptionRunRow | None:
        """Select only; the service takes owner, parent and run locks in that order."""
        return self.db.scalar(
            select(ReadSubscriptionRunRow)
            .join(ReadSubscriptionRow)
            .where(
                ReadSubscriptionRow.namespace == self.namespace,
                ReadSubscriptionRow.state.in_(("active", "completed")),
                self._eligible(now),
            )
            .order_by(ReadSubscriptionRunRow.available_at, ReadSubscriptionRunRow.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )

    def next_due(self) -> datetime | None:
        row = ReadSubscriptionRunRow
        value = self.db.scalar(
            select(
                func.min(
                    case((row.state == "running", row.lease_expires_at), else_=row.available_at)
                )
            )
            .join(ReadSubscriptionRow, row.subscription_id == ReadSubscriptionRow.id)
            .where(
                ReadSubscriptionRow.namespace == self.namespace,
                ReadSubscriptionRow.state.in_(("active", "completed")),
                row.state.in_(("pending", "running", "retry")),
            )
        )
        return cast(datetime | None, value)

    def due_calendar(self, now: datetime) -> ReadSubscriptionRow | None:
        row = ReadSubscriptionRow
        return self.db.scalar(
            select(row)
            .where(row.namespace == self.namespace, row.state == "active", row.next_due_at <= now)
            .order_by(row.next_due_at, row.id)
            .limit(1)
        )

    def prunable_history(
        self, parent: ReadSubscriptionRow, cutoff: datetime
    ) -> tuple[ReadSubscriptionRunRow, ...]:
        row = ReadSubscriptionRunRow
        recent = (
            select(row.ordinal)
            .where(row.subscription_id == parent.id)
            .order_by(row.ordinal.desc())
            .offset(31)
            .limit(1)
            .correlate(None)
            .scalar_subquery()
        )
        return tuple(
            self.db.scalars(
                select(row)
                .where(
                    row.subscription_id == parent.id,
                    row.id != parent.last_run_id,
                    row.ordinal < recent,
                    row.updated_at < cutoff,
                    row.state.in_(("ready", "unavailable", "cancelled", "skipped")),
                )
                .order_by(row.ordinal)
                .limit(20)
            )
        )
