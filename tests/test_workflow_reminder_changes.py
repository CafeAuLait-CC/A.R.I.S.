"""Declared changes require current owner, exact source, and original Core confirmation."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.schemas import ReminderQuery
from aris.plugins.builtins import built_in_manifests
from aris.plugins.manifest import ReadWorkflowManifest
from aris.plugins.registry_schemas import ChangeReadWorkflowState, SaveReadWorkflow
from aris.plugins.trial import TrialReadWorkflow
from tests.test_member_portal_api import login, perform, post
from tests.test_personal_reminders import count, create, execution, members, reminders
from tests.test_reminder_replacement import original
from tests.test_workflow_registry import context
from tests.test_workflow_reminder_handoffs import build, prepare

__all__ = ["members", "reminders"]


def change(client, reminder, *, operation="replace", plugin=None):
    id = plugin or (
        "plugin.aris.delay_reminder" if operation == "replace" else "plugin.aris.cancel_reminder"
    )
    catalog = post(
        client,
        "/internal/members/general",
        {"intent": "read_workflow_catalog"},
        accept=WORKSPACE_MEDIA_TYPE,
    )
    assert catalog.status_code == 200, catalog.text
    chosen = next(row for row in catalog.json()["workflows"] if row["manifest"]["plugin_id"] == id)
    return post(
        client,
        "/internal/members/general",
        {
            "intent": "read_workflow",
            "request": {
                "plugin_id": id,
                "version": chosen["manifest"]["version"],
                "fingerprint": chosen["fingerprint"],
                "parameters": {
                    "reminder_id": str(reminder.id),
                    **({"minutes": "30"} if operation == "replace" else {}),
                },
            },
        },
        accept=WORKSPACE_MEDIA_TYPE,
    )


@pytest.mark.parametrize("repeated", (False, True))
def test_extension_delay_and_cancel_are_owner_bound_confirmed_and_keep_history(
    reminders, settings, repeated
):
    s = reminders
    first = original(s, repeated)
    foreign = create(s, s.member, body="Private other member reminder")
    app, graph, parent = build(s, settings)
    changes = parent.changes
    with TestClient(app) as client:
        login(client)
        denied = change(client, foreign)
        assert denied.status_code == 200 and denied.json()["state"] != "completed"
        assert not denied.json().get("reminder_change_proposals")
        assert "Private other member reminder" not in denied.text
        before = count(s, ReminderRow), count(s, NotificationOutbox)
        response = change(client, first)
        assert response.status_code == 200, response.text
        value = response.json()
        assert value["state"] == "completed" and value["attempted_calls"] == 2
        assert "proposals" not in value and len(value["reminder_change_proposals"]) == 1
        proposal = value["reminder_change_proposals"][0]
        token = proposal["token"]
        grant = changes.signer.read(token)
        assert grant.owner_id == s.admin and grant.operation == "replace"
        assert grant.source.revision == 0 and proposal["task_id"] == grant.source.task_id
        assert grant.parameters.previous.id == first.id
        assert grant.parameters.replacement.text == first.text
        assert grant.parameters.replacement.repeat == first.repeat
        assert grant.parameters.replacement.due_at == s.clock[0] + timedelta(minutes=30)
        assert (count(s, ReminderRow), count(s, NotificationOutbox)) == before
        with pytest.raises(DomainError) as other, s.manager.sessions.begin() as db:
            changes.execute(db, execution(s, s.member), token, "replace")
        assert other.value.status == 403
        with pytest.raises(DomainError):
            parent.signer.read(token)
        old = prepare(client).json()["proposals"][0]["token"]
        with pytest.raises(DomainError):
            changes.signer.read(old)
        for command in ("plugin.create_reminder", "plugin.cancel_reminder"):
            swapped = post(
                client,
                "/internal/commands",
                {"command": command, "parameters": {"token": token}},
                "change-wrong-" + command,
            )
            assert swapped.status_code == 422
        saved = perform(
            client, graph, "plugin.replace_reminder", {"token": token}, "workflow-change-confirm"
        )
        result = saved["outcome"]["result"]
        assert (
            result["previous"]["id"] == str(first.id) and result["previous"]["state"] == "cancelled"
        )
        assert result["reminder"]["id"] == str(grant.parameters.replacement.id)
        assert (result["reminder"].get("repeat") is not None) == repeated
        assert count(s, ReminderRow) == before[0] + 1 and count(s, NotificationOutbox) == 0
        s.clock[0] += timedelta(minutes=6)
        duplicate = post(
            client,
            "/internal/commands",
            {"command": "plugin.replace_reminder", "parameters": {"token": token}},
            "workflow-change-confirm",
        )
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"]
        assert duplicate.json()["outcome"]["result"] == result
        with pytest.raises(DomainError) as expired, s.manager.sessions.begin() as db:
            changes.execute(db, execution(s), token, "replace")
        assert expired.value.code == "PLUGIN_PROPOSAL_EXPIRED"
        upcoming = s.service.read(s.subject, ReminderQuery()).reminders
        updated = next(row for row in upcoming if row.id == grant.parameters.replacement.id)
        cancelling = change(client, updated, operation="cancel")
        assert cancelling.status_code == 200, cancelling.text
        cancel_proposal = cancelling.json()["reminder_change_proposals"][0]
        cancelled = perform(
            client,
            graph,
            "plugin.cancel_reminder",
            {"token": cancel_proposal["token"]},
            "workflow-cancel-confirm",
        )
        assert cancelled["outcome"]["result"]["state"] == "cancelled"
        assert not s.service.read(s.subject, ReminderQuery()).reminders
        history = s.service.read(s.subject, ReminderQuery(state="history")).reminders
        assert {row.id for row in history} == {first.id, updated.id}
        if repeated:
            assert all(row.repeat.state == "cancelled" for row in history)
        with pytest.raises(DomainError) as stale, s.manager.sessions.begin() as db:
            changes.execute(db, execution(s), cancel_proposal["token"], "cancel")
        assert stale.value.code == "CONFLICT" and count(s, NotificationOutbox) == 0


def test_custom_change_source_staleness_and_domain_failure_preserve_original(reminders, settings):
    s = reminders
    first = original(s, True)
    existing = create(s, body="Existing own target")
    app, graph, parent = build(s, settings)
    changes = parent.changes
    registry = parent.registry
    management = registry.management(
        ExternalCommandActor(subject=s.subject, request_id="fixture-change-management")
    )
    assert len(management.builtins) == 13 and len(management.approved_capabilities) == 12
    template = next(
        value for value in built_in_manifests() if value.plugin_id == "plugin.aris.delay_reminder"
    )
    for operation in ("plugin.aris.cancel_reminder", "plugin.aris.delay_reminder"):
        preview = next(value for value in built_in_manifests() if value.plugin_id == operation)
        with pytest.raises(DomainError) as denied:
            registry.trial_declaration(
                ExternalCommandActor(subject=s.subject, request_id="fixture-change-trial"),
                TrialReadWorkflow(
                    manifest_json=preview.model_dump_json(),
                    parameters={"reminder_id": str(first.id)},
                ),
                graph.functional_reads,
            )
        assert denied.value.code == "PLUGIN_TRIAL_QUERY_ONLY"
        invalid = preview.model_dump(mode="json")
        invalid["parameters"][0]["default"] = str(first.id)
        with pytest.raises(ValidationError):
            ReadWorkflowManifest.model_validate(invalid)
    manifest = template.model_copy(
        update={
            "plugin_id": "plugin.fixture.change",
            "provided_tools": ("plugin.fixture.change.run",),
        }
    )
    with s.manager.sessions.begin() as db:
        registry.change(
            db,
            context(s.admin),
            SaveReadWorkflow(
                manifest_json=manifest.model_dump_json(),
                expected_revision=0,
                approved_permissions=manifest.permissions,
                enabled=True,
            ),
        )
    with TestClient(app) as client:
        login(client)
        response = change(client, first, plugin=manifest.plugin_id)
        assert response.status_code == 200, response.text
        token = response.json()["reminder_change_proposals"][0]["token"]
        grant = changes.signer.read(token)
        assert grant.source.revision == 1
        bad = grant.model_copy(
            update={
                "parameters": grant.parameters.model_copy(
                    update={
                        "replacement": grant.parameters.replacement.model_copy(
                            update={"id": existing.id}
                        )
                    }
                )
            }
        )
        with pytest.raises(DomainError) as conflict, s.manager.sessions.begin() as db:
            changes.execute(db, execution(s), changes.signer.seal(bad), "replace")
        assert conflict.value.code == "CONFLICT"
        assert (
            next(
                row
                for row in s.service.read(s.subject, ReminderQuery()).reminders
                if row.id == first.id
            ).state
            == "scheduled"
        )
        assert count(s, ReminderRow) == 2 and count(s, NotificationOutbox) == 0
        with s.manager.sessions.begin() as db:
            registry.change(
                db,
                context(s.admin),
                ChangeReadWorkflowState(
                    plugin_id=manifest.plugin_id, expected_revision=1, state="disabled"
                ),
            )
        with pytest.raises(DomainError) as disabled, s.manager.sessions.begin() as db:
            changes.execute(db, execution(s), token, "replace")
        assert disabled.value.code == "PLUGIN_CHANGED"
        with s.manager.sessions.begin() as db:
            registry.change(
                db,
                context(s.admin),
                ChangeReadWorkflowState(
                    plugin_id=manifest.plugin_id, expected_revision=2, state="enabled"
                ),
            )
        with pytest.raises(DomainError) as revised, s.manager.sessions.begin() as db:
            changes.execute(db, execution(s), token, "replace")
        assert revised.value.code == "PLUGIN_CHANGED"
        fresh = change(client, first, plugin=manifest.plugin_id).json()[
            "reminder_change_proposals"
        ][0]
        assert changes.signer.read(fresh["token"]).source.revision == 3
        for malformed in (
            fresh["token"] + "x",
            "invalid.token",
            fresh["token"].split(".")[0] + "." + "0" * 64,
        ):
            with pytest.raises(DomainError) as invalid:
                changes.signer.read(malformed)
            assert invalid.value.code == "PLUGIN_PROPOSAL_INVALID"
        assert {row.id for row in s.service.read(s.subject, ReminderQuery()).reminders} == {
            first.id,
            existing.id,
        }
        assert not s.service.read(s.subject, ReminderQuery(state="history")).reminders
