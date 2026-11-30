from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.modules.reminders.models import ReminderSeriesRow


class ReminderSeriesRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, id: UUID, *, lock: bool = False) -> ReminderSeriesRow | None:
        statement = select(ReminderSeriesRow).where(ReminderSeriesRow.id == str(id))
        if lock:
            statement = statement.with_for_update()
        return self.session.scalar(statement.execution_options(populate_existing=True))

    def get_many(self, ids: tuple[UUID, ...]) -> dict[str, ReminderSeriesRow]:
        if len(ids) > 50 or len(set(ids)) != len(ids):
            raise ValueError("Reminder series page requires at most fifty distinct IDs")
        if not ids:
            return {}
        return {
            row.id: row
            for row in self.session.scalars(
                select(ReminderSeriesRow).where(ReminderSeriesRow.id.in_(tuple(map(str, ids))))
            )
        }

    def add(self, row: ReminderSeriesRow) -> None:
        self.session.add(row)
