from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.schemas import (
    CancelReminder,
    CreateReminder,
    PreviewReminderCreation,
    PreviewReminderReplacement,
    ReminderQuery,
    ReplaceReminder,
)
from tests.test_member_portal_api import login, perform, post
from tests.test_personal_reminders import CONTEXT, count, execution, members, reminders

__all__ = ["members", "reminders"]


def original(s, repeated=False):
    request = CreateReminder(
        id=uuid4(),
        due_at=s.clock[0] + timedelta(minutes=10),
        text="Original reminder",
        repeat={"frequency": "daily", "timezone": "UTC"} if repeated else None,
    )
    with s.manager.sessions.begin() as db:
        s.service.create_in_transaction(db, execution(s), request)
    return request


def change(s, request, *, new_id=None, due=None):
    return ReplaceReminder(
        previous=CancelReminder(
            id=request.id,
            expected_version=1,
            expected_series_version=1 if request.repeat else None,
        ),
        replacement=CreateReminder(
            id=new_id or uuid4(),
            due_at=due or s.clock[0] + timedelta(minutes=20),
            text="Updated reminder",
            repeat={"frequency": "weekly", "timezone": "UTC"} if request.repeat else None,
        ),
    )


def test_replacement_preview_preserves_omitted_rules_and_full_capacity_without_writing(reminders):
    s = reminders
    first, second = original(s, True), original(s, True)
    actor = ExternalCommandActor(subject=s.subject, request_id="fixture-edit-preview")
    with s.manager.sessions.begin() as db:
        for index in range(98):
            s.service.create_in_transaction(
                db,
                execution(s),
                CreateReminder(
                    id=uuid4(), due_at=s.clock[0] + timedelta(hours=1), text=f"Other {index}"
                ),
            )
    before = count(s, ReminderRow), count(s, NotificationOutbox)
    query = PreviewReminderReplacement(id=first.id, due_at=s.clock[0] + timedelta(minutes=20))
    preview = s.service.preview_replacement(actor, query)
    other = s.service.preview_replacement(actor, query.model_copy(update={"id": second.id}))
    assert preview.parameters.replacement.id != other.parameters.replacement.id
    assert preview.parameters.replacement.text == first.text
    assert preview.parameters.replacement.repeat == first.repeat
    assert preview.parameters.previous.expected_series_version == 1
    one_off = s.service.preview_replacement(actor, query.model_copy(update={"clear_repeat": True}))
    assert one_off.parameters.replacement.repeat is None
    assert (count(s, ReminderRow), count(s, NotificationOutbox)) == before == (100, 0)
    with pytest.raises(DomainError) as full:
        s.service.preview_creation(
            actor,
            PreviewReminderCreation(due_at=s.clock[0] + timedelta(minutes=30), text="New one"),
        )
    assert full.value.code == "REMINDER_LIMIT"
    for changed, status in (
        (PreviewReminderReplacement(id=first.id, text=first.text), 422),
        (query.model_copy(update={"replacement_id": second.id}), 409),
        (query.model_copy(update={"due_at": s.clock[0] + timedelta(seconds=30)}), 422),
    ):
        with pytest.raises(DomainError) as invalid:
            s.service.preview_replacement(actor, changed)
        assert invalid.value.status == status
    member = actor.model_copy(
        update={"subject": s.subject.model_copy(update={"external_id": "UMEMBER"})}
    )
    with pytest.raises(DomainError) as cross_user:
        s.service.preview_replacement(member, query)
    assert cross_user.value.status == 404
    with s.manager.sessions.begin() as db:
        saved = s.service.replace_in_transaction(db, execution(s), preview.parameters)
    assert saved.previous.state == "cancelled" and saved.reminder.repeat.rule == first.repeat
    assert count(s, ReminderRow) == 101 and count(s, NotificationOutbox) == 0
    with pytest.raises(DomainError) as stale:
        s.service.preview_replacement(actor, query)
    assert stale.value.status == 409


@pytest.mark.parametrize("repeated", (False, True))
def test_confirmed_replacement_keeps_history_and_only_sends_new_content(reminders, repeated):
    s = reminders
    request = original(s, repeated)
    update = change(s, request)
    with TestClient(s.app) as client:
        login(client)
        submitted = post(
            client,
            "/internal/commands",
            {"command": "reminder.replace_own", "parameters": update.model_dump(mode="json")},
            "replace-fixture",
        )
        assert submitted.status_code == 202
        assert submitted.json()["outcome"]["state"] == "awaiting_confirmation"
        assert count(s, ReminderRow) == 1 and s.scheduler.next_due_at() == request.due_at
        saved = perform(
            client,
            s.graph,
            "reminder.replace_own",
            update.model_dump(mode="json"),
            "replace-fixture",
        )
        result = saved["outcome"]["result"]
        assert result["previous"]["state"] == "cancelled"
        assert result["reminder"]["id"] == str(update.replacement.id)
        assert result["reminder"]["text"] == "Updated reminder"
        duplicate = post(
            client,
            "/internal/commands",
            {"command": "reminder.replace_own", "parameters": update.model_dump(mode="json")},
            "replace-fixture",
        )
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"]
        assert duplicate.json()["outcome"]["command_id"] == saved["command_id"]
        assert duplicate.json()["outcome"]["result"] == result
    upcoming = s.service.read(s.subject, ReminderQuery()).reminders
    assert len(upcoming) == 1 and upcoming[0].id == update.replacement.id
    history = s.service.read(s.subject, ReminderQuery(state="history")).reminders
    assert len(history) == 1 and history[0].text == "Original reminder"
    if repeated:
        assert history[0].repeat.state == "cancelled"
        assert upcoming[0].repeat.rule.frequency == "weekly"
    s.clock[0] = request.due_at
    assert s.scheduler.run_once(CONTEXT).state == "idle"
    s.clock[0] = update.replacement.due_at
    assert s.scheduler.run_once(CONTEXT).state == "completed"
    assert count(s, NotificationOutbox) == 1
    assert s.dispatcher.run_once().state == "delivered" and len(s.transport.sent) == 1
    assert s.scheduler.next_due_at() == (
        update.replacement.due_at + timedelta(days=7) if repeated else None
    )


@pytest.mark.parametrize("repeated", (False, True))
def test_replacement_rejection_rolls_back_original_schedule_and_prevents_second_edit(
    reminders, repeated
):
    s = reminders
    request = original(s, repeated)
    valid = change(s, request)
    rejected = [
        change(s, request, due=s.clock[0] + timedelta(seconds=20)),
        valid.model_copy(
            update={"previous": valid.previous.model_copy(update={"expected_version": 2})}
        ),
    ]
    if repeated:
        rejected.append(
            valid.model_copy(
                update={
                    "previous": valid.previous.model_copy(update={"expected_series_version": None})
                }
            )
        )
    for value in rejected:
        with pytest.raises(DomainError):
            with s.manager.sessions.begin() as db:
                s.service.replace_in_transaction(db, execution(s), value)
        assert s.scheduler.next_due_at() == request.due_at
        assert count(s, ReminderRow) == 1
    with pytest.raises(DomainError):
        with s.manager.sessions.begin() as db:
            s.service.replace_in_transaction(db, execution(s, s.member), valid)
    other = original(s)
    with pytest.raises(DomainError, match="replacement reminder already exists"):
        with s.manager.sessions.begin() as db:
            s.service.replace_in_transaction(db, execution(s), change(s, request, new_id=other.id))
    assert s.scheduler.next_due_at() == request.due_at
    with s.manager.sessions.begin() as db:
        s.service.replace_in_transaction(db, execution(s), valid)
    with pytest.raises(DomainError, match="changed or delivery"):
        with s.manager.sessions.begin() as db:
            s.service.replace_in_transaction(db, execution(s), change(s, request))
    assert count(s, ReminderRow) == 3


def test_two_postgres_editors_cannot_create_two_replacements(reminders):
    s = reminders
    if s.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL reminder replacement arbitration")
    request = original(s, True)
    barrier = Barrier(2)

    def replace(value):
        barrier.wait()
        try:
            with s.manager.sessions.begin() as db:
                s.service.replace_in_transaction(db, execution(s), value)
            return "replaced"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(replace, change(s, request)) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == ["CONFLICT", "replaced"]
    assert count(s, ReminderRow) == 2
    assert len(s.service.read(s.subject, ReminderQuery()).reminders) == 1


def test_postgres_due_and_replacement_never_deliver_both(reminders):
    s = reminders
    if s.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL scheduler and replacement arbitration")
    request = original(s)
    s.clock[0] = request.due_at
    claimed = s.scheduler.claim(CONTEXT)
    update = change(s, request)
    barrier = Barrier(2)

    def replace():
        barrier.wait()
        try:
            with s.manager.sessions.begin() as db:
                s.service.replace_in_transaction(db, execution(s), update)
            return "replaced"
        except DomainError as error:
            return error.code

    def due():
        barrier.wait()
        return s.scheduler.execute(CONTEXT, claimed).state

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(replace), pool.submit(due)
        outcome, state = a.result(timeout=10), b.result(timeout=10)
    assert (outcome, state, count(s, NotificationOutbox), count(s, ReminderRow)) in {
        ("replaced", "lost_claim", 0, 2),
        ("CONFLICT", "completed", 1, 1),
    }
