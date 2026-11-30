"""Recurring definitions share the original instance scheduler and delivery authority."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.reminders.models import ReminderRow, ReminderSeriesRow
from aris.modules.reminders.recurrence import Occurrence, final_ordinal, next_occurrence
from aris.modules.reminders.repo import ReminderRepository
from aris.modules.reminders.schemas import (
    CancelReminder,
    CreateReminder,
    RecurrenceView,
    ReminderView,
    fingerprint,
)
from aris.modules.reminders.series_repo import ReminderSeriesRepository

if TYPE_CHECKING:
    from aris.modules.reminders.service import ReminderService


def inconsistent() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Recurring reminder evidence differs", 503)


def instance_id(series_id: UUID, occurrence: Occurrence) -> UUID:
    if occurrence.ordinal == 0:
        return series_id
    return uuid5(
        NAMESPACE_URL,
        "aris.reminder.series/"
        + str(series_id)
        + "/"
        + str(occurrence.ordinal)
        + "/"
        + occurrence.due_at.isoformat(),
    )


class ReminderSeriesService:
    def __init__(self, service: "ReminderService") -> None:
        self.service = service

    @staticmethod
    def audit(
        db: Session, row: ReminderSeriesRow, action: str, actor: str, request_id: str
    ) -> None:
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=actor,
                action=action,
                target=row.id,
                request_id=request_id,
                recorded_at=utc(row.updated_at),
                changes={
                    "version": row.version,
                    "current_reminder_id": row.current_id,
                    "ordinal": row.ordinal,
                    "skipped": row.skipped,
                },
            )
        )

    def start(
        self, db: Session, execution: CommandExecution, request: CreateReminder
    ) -> ReminderView:
        assert request.repeat is not None
        repo = ReminderSeriesRepository(db)
        series = repo.get(request.id, lock=True)
        if series is not None:
            if (series.owner_id, series.namespace) != (
                str(execution.actor_id),
                self.service.namespace.namespace,
            ):
                raise DomainError("NOT_FOUND", "Reminder was not found", 404)
            if self.definition(series) != request:
                raise DomainError("CONFLICT", "Recurring reminder ID has different content", 409)
            first = ReminderRepository(db).get(request.id, lock=True)
            if (
                first is None
                or series.state != "active"
                or series.current_id != str(request.id)
                or first.state != "scheduled"
            ):
                raise DomainError("CONFLICT", "This recurring reminder has already started", 409)
            return self.service.view(
                first, repeat=self.info(db, first, series=series, current=first)
            )
        if ReminderRepository(db).get(request.id, lock=True) is not None:
            raise DomainError("CONFLICT", "Reminder ID has different content", 409)
        now = utc(self.service.clock())
        series = ReminderSeriesRow(
            id=str(request.id),
            namespace=self.service.namespace.namespace,
            owner_id=str(execution.actor_id),
            definition=request.model_dump_json(),
            fingerprint=fingerprint(request, execution.actor_id, self.service.namespace.namespace),
            current_id=str(request.id),
            ordinal=0,
            skipped=0,
            state="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        if len(series.definition.encode()) > 8192:
            raise DomainError("VALIDATION_ERROR", "Recurring reminder definition is too large", 422)
        repo.add(series)
        db.flush()
        content = CreateReminder(id=request.id, due_at=request.due_at, text=request.text)
        first, created = self.service._create_instance(
            db,
            execution.actor_id,
            execution.request_id,
            content,
            series_id=series.id,
            series_ordinal=0,
        )
        assert created
        self.service.audit(db, execution, first, "reminder.created", utc(first.created_at))
        self.audit(
            db, series, "reminder.series_created", str(execution.actor_id), execution.request_id
        )
        return self.service.view(first, repeat=self.info(db, first, series=series, current=first))

    @staticmethod
    def definition(series: ReminderSeriesRow) -> CreateReminder:
        try:
            if len(series.definition.encode()) > 8192:
                raise ValueError("Recurring reminder definition is too large")
            request = CreateReminder.model_validate_json(series.definition)
            if (
                request.repeat is None
                or str(request.id) != series.id
                or request.model_dump_json() != series.definition
                or fingerprint(request, UUID(series.owner_id), series.namespace)
                != series.fingerprint
            ):
                raise ValueError("Recurring definition differs")
            return request
        except (ValueError, TypeError, RecursionError):
            raise inconsistent() from None

    def advance(self, db: Session, row: ReminderRow, request_id: str, now: datetime) -> None:
        if row.series_id is None:
            return
        series = ReminderSeriesRepository(db).get(UUID(row.series_id), lock=True)
        if series is None:
            raise inconsistent()
        definition = self.definition(series)
        current = self.instance(row, series, definition)
        if (
            series.state != "active"
            or series.current_id != row.id
            or current.ordinal != series.ordinal
            or row.state not in {"dispatching", "expired"}
        ):
            raise inconsistent()
        assert definition.repeat is not None
        next_value = next_occurrence(definition.due_at, definition.repeat, now)
        series.version += 1
        series.updated_at = now
        if next_value is None:
            last = final_ordinal(definition.due_at, definition.repeat)
            series.skipped += max(
                0, (last if last is not None else series.ordinal) - series.ordinal
            )
            series.state = "completed"
        else:
            if next_value.ordinal <= series.ordinal:
                raise inconsistent()
            next_id = instance_id(UUID(series.id), next_value)
            series.skipped += next_value.ordinal - series.ordinal - 1
            series.current_id, series.ordinal = str(next_id), next_value.ordinal
            content = CreateReminder(id=next_id, due_at=next_value.due_at, text=definition.text)
            _, created = self.service._create_instance(
                db,
                UUID(series.owner_id),
                request_id,
                content,
                series_id=series.id,
                series_ordinal=next_value.ordinal,
                minimum_delay=timedelta(0),
            )
            if not created:
                raise inconsistent()
        self.audit(db, series, "reminder.series_advanced", "system:reminders", request_id)

    def prepare_stop(
        self, db: Session, row: ReminderRow, request: CancelReminder
    ) -> ReminderSeriesRow | None:
        if row.series_id is None:
            if request.expected_series_version is not None:
                raise DomainError("CONFLICT", "This reminder has no recurring definition", 409)
            return None
        if request.expected_series_version is None:
            raise DomainError("CONFLICT", "Review the recurring reminder before stopping it", 409)
        series = ReminderSeriesRepository(db).get(UUID(row.series_id), lock=True)
        if series is None:
            raise inconsistent()
        current = self.instance(row, series, self.definition(series))
        duplicate = (
            series.state == "cancelled"
            and row.state == "cancelled"
            and series.version == request.expected_series_version + 1
            and row.version == request.expected_version + 1
        )
        pending = (
            series.state == "active"
            and row.state == "scheduled"
            and series.version == request.expected_series_version
        )
        if (
            series.current_id != row.id
            or series.ordinal != current.ordinal
            or not (duplicate or pending)
        ):
            raise DomainError(
                "CONFLICT", "Recurring reminder changed; reload before stopping it", 409
            )
        return series

    def stop(
        self,
        db: Session,
        series: ReminderSeriesRow | None,
        execution: CommandExecution,
        now: datetime,
    ) -> None:
        if series is None or series.state == "cancelled":
            return
        series.state, series.updated_at = "cancelled", now
        series.version += 1
        self.audit(
            db, series, "reminder.series_cancelled", str(execution.actor_id), execution.request_id
        )

    @staticmethod
    def instance(
        row: ReminderRow, series: ReminderSeriesRow, definition: CreateReminder
    ) -> Occurrence:
        try:
            if row.series_ordinal is None or row.series_ordinal < 0:
                raise inconsistent()
            # Keep the UTC instance captured when scheduled. A timezone-data
            # update must not reinterpret a past or already pending delivery.
            occurrence = Occurrence(utc(row.due_at), row.series_ordinal)
            content = CreateReminder(id=UUID(row.id), due_at=utc(row.due_at), text=row.body)
            if (
                str(instance_id(UUID(series.id), occurrence)) != row.id
                or (occurrence.ordinal == 0 and occurrence.due_at != definition.due_at)
                or (occurrence.ordinal > 0 and occurrence.due_at <= definition.due_at)
                or row.series_id != series.id
                or (row.owner_id, row.namespace) != (series.owner_id, series.namespace)
                or row.body != definition.text
                or fingerprint(content, UUID(row.owner_id), row.namespace) != row.fingerprint
            ):
                raise ValueError("Recurring instance differs")
            return occurrence
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise inconsistent() from None

    def info(
        self,
        db: Session,
        row: ReminderRow,
        *,
        series: ReminderSeriesRow | None = None,
        current: ReminderRow | None = None,
    ) -> RecurrenceView | None:
        if row.series_id is None:
            return None
        try:
            series = series or ReminderSeriesRepository(db).get(UUID(row.series_id))
            if series is None:
                raise inconsistent()
            definition = self.definition(series)
            current = current or ReminderRepository(db).get(UUID(series.current_id))
            if current is None:
                raise inconsistent()
            head = self.instance(current, series, definition)
            original = self.instance(row, series, definition)
            states = {
                "active": {"scheduled"},
                "cancelled": {"cancelled"},
                "completed": {"dispatching", "expired"},
            }
            if (
                head.ordinal != series.ordinal
                or original.ordinal > series.ordinal
                or current.state not in states.get(series.state, set())
            ):
                raise inconsistent()
            assert definition.repeat is not None
            return RecurrenceView.model_validate(
                {
                    "series_id": UUID(series.id),
                    "series_version": series.version,
                    "rule": definition.repeat,
                    "state": series.state,
                    "next_due_at": utc(current.due_at) if series.state == "active" else None,
                    "skipped": series.skipped,
                }
            )
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise inconsistent() from None

    def page(self, db: Session, rows: tuple[ReminderRow, ...]) -> dict[str, RecurrenceView]:
        repeated = tuple(row for row in rows if row.series_id is not None)
        if not repeated:
            return {}
        try:
            ids = tuple(
                UUID(id) for id in sorted({row.series_id for row in repeated if row.series_id})
            )
            series = ReminderSeriesRepository(db).get_many(ids)
            current = {row.id: row for row in rows}
            missing = tuple(
                UUID(id) for id in sorted({r.current_id for r in series.values()} - current.keys())
            )
            current.update(ReminderRepository(db).get_many(missing))
            result = {}
            for row in repeated:
                definition = series.get(row.series_id or "")
                if definition is None or definition.current_id not in current:
                    raise inconsistent()
                value = self.info(
                    db, row, series=definition, current=current[definition.current_id]
                )
                assert value is not None
                result[row.id] = value
            return result
        except (ValueError, TypeError):
            raise inconsistent() from None
