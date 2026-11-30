import hashlib
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.schemas import ReminderQuery


class ReminderRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock_owner(self, owner: UUID, namespace: str) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(("aris.reminder.owner/" + namespace + str(owner)).encode()).digest()[
                    :8
                ],
                signed=True,
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def get(self, id: UUID, *, lock: bool = False) -> ReminderRow | None:
        statement = select(ReminderRow).where(ReminderRow.id == str(id))
        if lock:
            statement = statement.with_for_update()
        return self.session.scalar(statement.execution_options(populate_existing=True))

    def get_many(self, ids: tuple[UUID, ...]) -> dict[str, ReminderRow]:
        if len(ids) > 50 or len(set(ids)) != len(ids):
            raise ValueError("Reminder instance page requires at most fifty distinct IDs")
        if not ids:
            return {}
        return {
            row.id: row
            for row in self.session.scalars(
                select(ReminderRow).where(ReminderRow.id.in_(tuple(map(str, ids))))
            )
        }

    def scheduled_count(self, owner: UUID, namespace: str) -> int:
        return (
            self.session.scalar(
                select(func.count())
                .select_from(ReminderRow)
                .where(
                    ReminderRow.owner_id == str(owner),
                    ReminderRow.namespace == namespace,
                    ReminderRow.state == "scheduled",
                )
            )
            or 0
        )

    def notice(self, owner: UUID, namespace: str, event: UUID) -> ReminderRow | None:
        return self.session.scalar(
            select(ReminderRow).where(
                ReminderRow.owner_id == str(owner),
                ReminderRow.namespace == namespace,
                ReminderRow.notice_event_id == str(event),
            )
        )

    def add(self, row: ReminderRow) -> None:
        self.session.add(row)

    def page(self, owner: UUID, namespace: str, query: ReminderQuery) -> tuple[ReminderRow, ...]:
        row = ReminderRow
        statement = select(row).where(row.owner_id == str(owner), row.namespace == namespace)
        statement = (
            statement.where(row.state == "scheduled")
            if query.state == "upcoming"
            else statement.where(row.state != "scheduled")
        )
        if query.after is not None:
            prior = self.get(query.after)
            if prior is None or prior.owner_id != str(owner) or prior.namespace != namespace:
                raise DomainError("NOT_FOUND", "Reminder cursor was not found", 404)
            statement = statement.where(
                or_(row.due_at > prior.due_at, and_(row.due_at == prior.due_at, row.id > prior.id))
            )
        return tuple(
            self.session.scalars(statement.order_by(row.due_at, row.id).limit(query.limit + 1))
        )
