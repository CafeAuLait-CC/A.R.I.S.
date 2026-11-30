from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.modules.reminders.models import ReminderRow, ReminderSeriesRow
from aris.modules.reminders.recurrence import RecurrenceRule
from aris.modules.reminders.schemas import CancelReminder, CreateReminder, ReminderQuery
from tests.test_member_portal_api import login, perform
from tests.test_personal_reminders import CONTEXT, count, execution, members, reminders

__all__ = ["members", "reminders"]


def repeated(state, *, days=6):
    due = state.clock[0] + timedelta(minutes=10)
    return CreateReminder(
        id=uuid4(),
        due_at=due,
        text="Synthetic recurring reminder",
        repeat=RecurrenceRule(
            frequency="daily", timezone="UTC", until=(due + timedelta(days=days)).date()
        ),
    )


def test_recurring_confirmation_advances_one_instance_and_requires_explicit_stop_version(reminders):
    s = reminders
    request = repeated(s)
    with TestClient(s.app) as client:
        login(client)
        saved = perform(
            client, s.graph, "reminder.create_own", request.model_dump(mode="json"), "repeat-create"
        )
        assert saved["outcome"]["result"]["repeat"]["series_version"] == 1
    first = s.service.read(s.subject, ReminderQuery()).reminders[0]
    assert first.id == request.id and first.repeat.rule == request.repeat
    assert (
        s.service.read(
            s.subject.model_copy(update={"external_id": "UMEMBER"}), ReminderQuery()
        ).reminders
        == ()
    )
    s.clock[0] = request.due_at
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    future = s.service.read(s.subject, ReminderQuery()).reminders[0]
    assert future.id != first.id and future.due_at == request.due_at + timedelta(days=1)
    assert future.repeat.series_id == request.id and future.repeat.series_version == 2
    assert count(s, ReminderRow) == 2 and count(s, ReminderSeriesRow) == 1
    assert s.dispatcher.run_once().state == "delivered" and len(s.transport.sent) == 1
    with pytest.raises(DomainError, match="Review the recurring reminder"):
        with s.manager.sessions.begin() as db:
            s.service.cancel_in_transaction(
                db, execution(s), CancelReminder(id=future.id, expected_version=1)
            )
    assert s.scheduler.next_due_at() == future.due_at
    stop = CancelReminder(id=future.id, expected_version=1, expected_series_version=2)
    with TestClient(s.app) as client:
        login(client)
        saved = perform(
            client, s.graph, "reminder.cancel_own", stop.model_dump(mode="json"), "repeat-stop"
        )
        assert saved["outcome"]["result"]["repeat"]["state"] == "cancelled"
    with s.manager.sessions.begin() as db:
        duplicate = s.service.cancel_in_transaction(db, execution(s), stop)
        assert duplicate.repeat.series_version == 3
    assert s.scheduler.next_due_at() is None
    s.clock[0] += timedelta(days=1)
    assert s.scheduler.run_once(CONTEXT).state == "idle" and s.dispatcher.run_once() is None
    assert len(s.transport.sent) == 1


def test_recurring_downtime_skips_backlog_and_finite_series_finishes_without_messages(reminders):
    s = reminders
    request = repeated(s)
    with s.manager.sessions.begin() as db:
        s.service.create_in_transaction(db, execution(s), request)
    s.clock[0] = request.due_at + timedelta(days=4, minutes=1)
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    future = s.service.read(s.subject, ReminderQuery()).reminders[0]
    assert future.due_at == request.due_at + timedelta(days=5) and future.repeat.skipped == 4
    assert count(s, ReminderRow) == 2 and count(s, NotificationOutbox) == 0
    s.clock[0] = request.due_at + timedelta(days=8)
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    assert s.service.read(s.subject, ReminderQuery()).reminders == ()
    history = s.service.read(s.subject, ReminderQuery(state="history")).reminders
    assert len(history) == 2 and all(
        x.state == "expired" and x.repeat.state == "completed" and x.repeat.skipped == 5
        for x in history
    )
    assert count(s, NotificationOutbox) == 0 and s.scheduler.next_due_at() is None


def test_recurring_saved_progress_and_definition_corruption_never_become_authoritative(reminders):
    s = reminders
    request = repeated(s)
    with s.manager.sessions.begin() as db:
        s.service.create_in_transaction(db, execution(s), request)
    with s.manager.sessions.begin() as db:
        db.execute(
            update(ReminderSeriesRow)
            .where(ReminderSeriesRow.id == str(request.id))
            .values(ordinal=2)
        )
    with pytest.raises(DomainError, match="Recurring reminder evidence differs"):
        s.service.read(s.subject, ReminderQuery())
    with s.manager.sessions.begin() as db:
        db.execute(
            update(ReminderSeriesRow)
            .where(ReminderSeriesRow.id == str(request.id))
            .values(ordinal=0, fingerprint="0" * 64)
        )
    s.clock[0] = request.due_at
    assert s.scheduler.run_once(CONTEXT).state == "retry"
    assert count(s, NotificationOutbox) == 0
    with s.manager.sessions() as db:
        assert db.get(ReminderRow, str(request.id)).state == "scheduled"


def test_postgres_recurring_stop_and_due_execution_share_one_owner_and_instance_order(
    reminders, database_url
):
    if not database_url.startswith("postgresql"):
        pytest.skip("requires PostgreSQL row locking")
    s = reminders
    request = repeated(s)
    with s.manager.sessions.begin() as db:
        s.service.create_in_transaction(db, execution(s), request)
    s.clock[0] = request.due_at
    claimed = s.scheduler.claim(CONTEXT)
    barrier = Barrier(2)

    def stop():
        barrier.wait()
        try:
            with s.manager.sessions.begin() as db:
                s.service.cancel_in_transaction(
                    db,
                    execution(s),
                    CancelReminder(id=request.id, expected_version=1, expected_series_version=1),
                )
            return "cancelled"
        except DomainError as error:
            return error.code

    def due():
        barrier.wait()
        return s.scheduler.execute(CONTEXT, claimed).state

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(stop), pool.submit(due)
        outcome, tick = a.result(timeout=10), b.result(timeout=10)
    with s.manager.sessions() as db:
        series = db.get(ReminderSeriesRow, str(request.id))
        state = db.get(ReminderRow, str(request.id)).state
    assert (outcome, tick, series.state, state, count(s, NotificationOutbox)) in {
        ("cancelled", "lost_claim", "cancelled", "cancelled", 0),
        ("CONFLICT", "completed", "active", "dispatching", 1),
    }
    if outcome == "CONFLICT":
        future = s.service.read(s.subject, ReminderQuery()).reminders[0]
        with s.manager.sessions.begin() as db:
            s.service.cancel_in_transaction(
                db,
                execution(s),
                CancelReminder(
                    id=future.id,
                    expected_version=future.version,
                    expected_series_version=future.repeat.series_version,
                ),
            )
    assert s.scheduler.next_due_at() is None
