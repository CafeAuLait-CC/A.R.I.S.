"""Model reads cannot schedule a reminder without the existing human confirmation."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select

from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
)
from aris.core.access.models import RoleBinding
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.notifications.models import NotificationOutbox
from aris.core.scheduler.models import ScheduledJobRow
from aris.intelligence.model_records import ModelRunRow
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.schemas import GLOBAL, PERMISSION
from tests.test_member_portal_api import perform, post
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import MEMBER_TOKEN, NOW
from tests.test_member_portal_core import members as members
from tests.test_member_reservation_changes import confirm
from tests.test_model_reservation_handoff import capture, queues
from tests.test_model_workspace_api import login, save
from tests.test_model_workspace_api import model_app as model_app

CONFIG = {"reminder_user_ids": ("UADMIN", "UMEMBER"), "own_reservation_changes": True}


def setup(model_app, portal):
    client, executor, _ = model_app
    _, graph, manager, admin = portal
    connection = save(client, login(client)).json()["id"]
    headers = login(client, MEMBER_TOKEN)
    actor = ExternalCommandActor(
        subject=ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER"),
        request_id="fixture-model-reminder",
    )
    owner = executor.service.current_owner(actor)
    graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=admin, request_id="fixture-reminder-grants", reason="Fixture"
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="fixture-reminder", permissions=(PERMISSION,)),
                BindRole(user_id=owner, role_name="fixture-reminder", scope=GLOBAL, present=True),
            )
        ),
    )
    executor.tools = graph.functional_reads
    parameters = {
        "due_at": (NOW + timedelta(minutes=10)).isoformat(),
        "text": "My private reminder",
    }
    return client, graph, manager, owner, headers, connection, parameters


def captured(app, headers, connection, parameters, operation="create", *, purpose=None, plan=False):
    name = "nova.reminders." + operation + "_preview"
    tool = name.replace(".", "_")
    if plan:
        tool = "aris_read_plan"
        parameters = {
            "tasks": [
                {
                    "task_id": "reminder",
                    "role_id": "nova",
                    "call": {"name": name, "arguments": parameters},
                }
            ]
        }
    result, calls = capture(
        app,
        headers,
        connection,
        None,
        operation,
        tool=tool,
        arguments=parameters,
        purpose=purpose,
    )
    assert calls == 2
    return result


def suggestion(client, headers, result):
    return client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "reminder_suggestion",
            "run_id": result["id"],
            "evidence_id": result["evidence"][0]["id"],
        },
    )


def work(manager):
    with manager.sessions() as db:
        return queues(manager) + tuple(
            db.scalar(select(func.count()).select_from(row))
            for row in (ReminderRow, ScheduledJobRow, NotificationOutbox)
        )


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
def test_task_result_references_prepare_own_cancellation_and_preserve_source_links(
    model_app, portal
):
    client, graph, manager, owner, headers, connection, parameters = setup(model_app, portal)
    reminder_id = str(uuid4())
    perform(
        client, graph, "reminder.create_own", {**parameters, "id": reminder_id}, "seed-reference"
    )
    before = work(manager)
    result, calls = capture(
        model_app,
        headers,
        connection,
        None,
        "cancel",
        tool="aris_read_plan",
        arguments={
            "tasks": [
                {
                    "task_id": "mine",
                    "role_id": "nova",
                    "call": {"name": "nova.reminders.mine", "arguments": {}},
                },
                {
                    "task_id": "preview",
                    "role_id": "nova",
                    "call": {"name": "nova.reminders.cancel_preview", "arguments": {}},
                    "depends_on": ["mine"],
                    "references": {"id": {"task_id": "mine", "path": ["reminders", 0, "id"]}},
                },
            ]
        },
    )
    assert calls == 2 and len(result["evidence"]) == 2 and work(manager) == before
    source = result["evidence"][1]
    assert source["facts"]["parameters"]["id"] == reminder_id
    assert source["task"]["references"] == {
        "id": {"task_id": "mine", "path": ["reminders", 0, "id"]}
    }
    suggested = client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "reminder_suggestion",
            "run_id": result["id"],
            "evidence_id": source["id"],
        },
    )
    assert suggested.status_code == 200, suggested.text
    assert suggested.json()["proposal"]["reminder"]["id"] == reminder_id
    assert not suggested.json()["proposal"]["write_executed"] and work(manager) == before
    with manager.sessions.begin() as db:
        row = db.get(ModelRunRow, result["id"])
        details = json.loads(row.result_details)
        details["evidence"][1]["task"]["references"]["id"]["path"] = ["missing"]
        row.result_details = json.dumps(details)
    with pytest.raises(ValidationError):
        client.post(
            "/internal/members/general",
            headers=headers,
            json={"action": "run", "run_id": result["id"]},
        )
    assert work(manager) == before


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("conversation_purpose", ["resources", "nova"])
def test_assistant_reminder_reads_and_confirmation_round_trip(
    model_app, portal, recurring, conversation_purpose
):
    client, graph, manager, owner, headers, connection, parameters = setup(model_app, portal)
    if recurring:
        parameters["repeat"] = {"frequency": "daily", "timezone": "UTC"}
    before = work(manager)
    result = captured(
        model_app,
        headers,
        connection,
        parameters,
        purpose=conversation_purpose,
        plan=recurring and conversation_purpose == "resources",
    )
    assert result["purpose"] == conversation_purpose
    assert len(result["reminder_suggestions"]) == 1 and not result["reservation_suggestions"]
    assert bool(result["evidence"][0].get("task")) == (
        recurring and conversation_purpose == "resources"
    )
    assert work(manager) == before
    reviewed = suggestion(client, headers, result)
    assert reviewed.status_code == 200, reviewed.text
    preview = reviewed.json()["proposal"]
    assert preview["write_executed"] is False and preview["command"] == "reminder.create_own"
    assert work(manager) == before
    pending = post(
        client,
        "/internal/commands",
        {
            "command": preview["command"],
            "parameters": preview["parameters"],
        },
        "assistant-reminder-create",
    )
    assert pending.status_code == 202, pending.text
    assert graph.worker.run_once() is None and work(manager)[-3:] == (0, 0, 0)
    confirm(client, pending.json()["outcome"], "assistant-reminder-confirm")
    assert graph.worker.run_once().state == "succeeded"
    with manager.sessions() as db:
        row = db.get(ReminderRow, preview["parameters"]["id"])
        assert (
            row.owner_id == str(owner)
            and row.state == "scheduled"
            and row.body == parameters["text"]
        )
    assert work(manager)[-3:] == (1, 1, 0)
    assert suggestion(client, headers, result).status_code == 409
    mine, _ = capture(
        model_app,
        headers,
        connection,
        None,
        "mine",
        tool="nova_reminders_mine",
        arguments={},
        purpose=conversation_purpose,
    )
    assert mine["evidence"][0]["facts"]["reminders"][0]["id"] == preview["parameters"]["id"]
    assert not mine["reminder_suggestions"]
    original_id = preview["parameters"]["id"]
    before_edit = work(manager)
    edit = captured(
        model_app,
        headers,
        connection,
        {
            "id": original_id,
            "due_at": (NOW + timedelta(minutes=20)).isoformat(),
            "text": "Updated reminder",
        },
        "replace",
        purpose=conversation_purpose,
    )
    assert len(edit["reminder_suggestions"]) == 1 and work(manager) == before_edit
    changed = suggestion(client, headers, edit)
    assert changed.status_code == 200, changed.text
    replacement = changed.json()["proposal"]
    assert replacement["operation"] == "replace" and replacement["write_executed"] is False
    assert replacement["reminder"]["text"] == parameters["text"]
    assert replacement["parameters"]["previous"]["id"] == original_id
    assert replacement["parameters"]["replacement"]["id"] != original_id
    assert bool(replacement["parameters"]["replacement"].get("repeat")) == recurring
    assert work(manager) == before_edit
    perform(
        client, graph, replacement["command"], replacement["parameters"], "assistant-reminder-edit"
    )
    assert suggestion(client, headers, edit).status_code == 409
    with manager.sessions() as db:
        assert db.get(ReminderRow, original_id).state == "cancelled"
        assert db.get(ReminderRow, original_id).body == parameters["text"]
    preview["parameters"] = replacement["parameters"]["replacement"]
    assert work(manager)[-3:] == (2, 2, 0)
    cancel = captured(
        model_app,
        headers,
        connection,
        {"id": preview["parameters"]["id"]},
        "cancel",
        purpose=conversation_purpose,
    )
    cancel_preview = suggestion(client, headers, cancel).json()["proposal"]
    assert cancel_preview["reminder"]["text"] == "Updated reminder"
    if recurring:
        assert cancel_preview["parameters"]["expected_series_version"] == 1
        assert cancel_preview["reminder"]["repeat"]["rule"]["frequency"] == "daily"
    perform(
        client,
        graph,
        cancel_preview["command"],
        cancel_preview["parameters"],
        "assistant-reminder-cancel",
    )
    with manager.sessions() as db:
        assert db.get(ReminderRow, preview["parameters"]["id"]).state == "cancelled"
    assert suggestion(client, headers, cancel).status_code == 409
    assert work(manager)[-3:] == (2, 2, 0)
    # New commands using an already cancelled creation ID cannot report a new creation.
    replay = post(
        client,
        "/internal/commands",
        {"command": preview["command"], "parameters": preview["parameters"]},
        "fresh-replay",
    )
    confirm(client, replay.json()["outcome"], "fresh-replay-confirm")
    assert graph.worker.run_once().state == "failed"
    assert work(manager)[-3:] == (2, 2, 0)
    assert suggestion(client, login(client), cancel).status_code == 404


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
def test_reminder_suggestion_rechecks_permission_time_and_current_state(model_app, portal, members):
    client, graph, manager, owner, headers, connection, parameters = setup(model_app, portal)
    result = captured(model_app, headers, connection, parameters)
    before = work(manager)
    with manager.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(owner)))
    assert suggestion(client, headers, result).status_code == 403
    members[-1][0] += timedelta(minutes=5)
    expired = suggestion(client, headers, result)
    assert (
        expired.status_code == 409 and expired.json()["error"]["code"] == "MODEL_PROPOSAL_EXPIRED"
    )
    assert work(manager) == before
    members[-1][0] = NOW
    # A separate cancellation between preview and confirmation is detected.
    graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=portal[-1], request_id="restore-reminder-grant", reason="Fixture"
        ),
        AdministrationBatch(
            changes=(
                BindRole(user_id=owner, role_name="fixture-reminder", scope=GLOBAL, present=True),
            )
        ),
    )
    parameters["id"] = str(uuid4())
    perform(client, graph, "reminder.create_own", parameters, "separate-create")
    cancel = captured(model_app, headers, connection, {"id": parameters["id"]}, "cancel")
    edit = captured(
        model_app,
        headers,
        connection,
        {"id": parameters["id"], "text": "Changed only in preview"},
        "replace",
    )
    assert suggestion(client, login(client), edit).status_code == 404
    headers = login(client, MEMBER_TOKEN)
    members[-1][0] = NOW + timedelta(minutes=5)
    assert suggestion(client, headers, edit).json()["error"]["code"] == "MODEL_PROPOSAL_EXPIRED"
    members[-1][0] = NOW
    with manager.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(owner)))
    assert suggestion(client, headers, edit).status_code == 403
    graph.portal.members.administration.apply(
        AdministrationContext(
            actor_id=portal[-1], request_id="restore-edit-grant", reason="Fixture"
        ),
        AdministrationBatch(
            changes=(
                BindRole(user_id=owner, role_name="fixture-reminder", scope=GLOBAL, present=True),
            )
        ),
    )
    perform(
        client,
        graph,
        "reminder.cancel_own",
        {"id": parameters["id"], "expected_version": 1},
        "separate-cancel",
    )
    assert suggestion(client, headers, cancel).json()["error"]["code"] == "MODEL_PROPOSAL_CHANGED"
    assert suggestion(client, headers, edit).json()["error"]["code"] == "MODEL_PROPOSAL_CHANGED"


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
def test_reminder_fabrication_and_forged_recipient_never_offer_confirmation(model_app, portal):
    client, _, manager, _, headers, connection, parameters = setup(model_app, portal)
    before = work(manager)
    forged, _ = capture(model_app, headers, connection, None, "create", pretend=True)
    assert not forged["reminder_suggestions"] and not forged["evidence"]
    for arguments, operation in (
        ({**parameters, "owner_id": str(uuid4())}, "create"),
        ({**parameters, "due_at": (NOW + timedelta(seconds=30)).isoformat()}, "create"),
        ({"id": str(uuid4())}, "cancel"),
        ({"id": str(uuid4()), "text": "Other person's reminder"}, "replace"),
        ({"id": str(uuid4()), "text": "Forged", "owner_id": str(uuid4())}, "replace"),
    ):
        result = captured(model_app, headers, connection, arguments, operation)
        assert not result["reminder_suggestions"] and result["evidence"][0]["facts"] is None
    assert work(manager) == before
