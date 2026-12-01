"""A declarative preview can only save through the authenticated owner's confirmed Core command."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.core.contracts import DomainError
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.modules.reminders.models import ReminderRow
from aris.plugins.builtins import built_in_manifests
from aris.plugins.handoff_signer import WorkflowHandoffSigner
from aris.plugins.registry_schemas import ChangeReadWorkflowState, SaveReadWorkflow
from tests.test_member_portal_api import login, perform, post
from tests.test_member_portal_core import ADMIN_TOKEN
from tests.test_member_portal_core import members as members
from tests.test_personal_reminders import count, execution
from tests.test_personal_reminders import reminders as reminders
from tests.test_workflow_registry import context

__all__ = ["members", "reminders"]


def build(state, settings):
    config = MemberRuntimeConfig(
        namespace=state.manager.administration.namespace,
        node_ids=("node-a",),
        origin="http://testserver",
        user_tokens=(
            {
                "subject": state.subject,
                "token": SecretStr(ADMIN_TOKEN),
            },
        ),
        confirmation_key=SecretStr("fixture-workflow-reminder-signing-key-1234567890"),
        reminder_user_ids=("UADMIN", "UMEMBER"),
        workspace_overview=True,
    )
    slack = SlackSettings(_env_file=None, team_id="", bot_token="", signing_secret="")
    graph = build_member_components(
        state.manager.sessions, settings, slack, config, clock=lambda: state.clock[0]
    )
    app = create_app(
        settings,
        slack,
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
        functional_reads=graph.functional_reads,
    )
    return app, graph, graph.portal.workflow_handoffs


def prepare(client, plugin="plugin.aris.quick_reminder", minutes="15"):
    catalog = post(
        client,
        "/internal/members/general",
        {"intent": "read_workflow_catalog"},
        accept=WORKSPACE_MEDIA_TYPE,
    )
    assert catalog.status_code == 200, catalog.text
    selected = next(w for w in catalog.json()["workflows"] if w["manifest"]["plugin_id"] == plugin)
    query = {
        "plugin_id": plugin,
        "version": selected["manifest"]["version"],
        "fingerprint": selected["fingerprint"],
        "parameters": {"text": "Only my synthetic reminder", "minutes": minutes},
    }
    return post(
        client,
        "/internal/members/general",
        {"intent": "read_workflow", "request": query},
        accept=WORKSPACE_MEDIA_TYPE,
    )


def test_workflow_preview_signature_owner_confirmation_and_original_receipt_survive_expiry(
    reminders, settings
):
    s = reminders
    app, graph, handoffs = build(s, settings)
    with TestClient(app) as client:
        login(client)
        result = prepare(client)
        assert result.status_code == 200, result.text
        value = result.json()
        assert value["state"] == "completed" and value["attempted_calls"] == 1
        proposal = value["proposals"][0]
        token = proposal["token"]
        grant = handoffs.signer.read(token)
        assert grant.owner_id == s.admin and grant.source.revision == 0
        assert grant.reminder.due_at == s.clock[0] + timedelta(minutes=15)
        assert grant.reminder.text == "Only my synthetic reminder"
        assert handoffs.signer.seal(grant) == token and not count(s, ReminderRow)
        for malformed in (token + "x", "not.a.valid.token", token.split(".")[0] + "." + "0" * 64):
            with pytest.raises(DomainError) as bad:
                handoffs.signer.read(malformed)
            assert bad.value.code == "PLUGIN_PROPOSAL_INVALID"
        with pytest.raises(DomainError):
            WorkflowHandoffSigner(SecretStr("different-private-signing-key-123456789")).read(token)
        with pytest.raises(DomainError) as foreign, s.manager.sessions.begin() as db:
            handoffs.execute(db, execution(s, s.member), token)
        assert foreign.value.status == 403 and not count(s, ReminderRow)
        # Confirmation precedes persistence and binds the exact handoff token.
        result = perform(
            client, graph, "plugin.create_reminder", {"token": token}, "workflow-reminder-confirm"
        )
        assert result["outcome"]["state"] == "succeeded" and count(s, ReminderRow) == 1
        s.clock[0] += timedelta(minutes=6)
        duplicate = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reminder", "parameters": {"token": token}},
            "workflow-reminder-confirm",
        )
        assert (
            duplicate.status_code == 200
            and duplicate.json()["outcome"]["command_id"] == result["command_id"]
        )
        assert count(s, ReminderRow) == 1
        with pytest.raises(DomainError) as expired, s.manager.sessions.begin() as db:
            handoffs.execute(db, execution(s), token)
        assert expired.value.code == "PLUGIN_PROPOSAL_EXPIRED"
        assert prepare(client, minutes="0").status_code == 422
        assert prepare(client, minutes="5").status_code == 200


def test_custom_workflow_disable_reenable_and_concurrent_save_keep_exact_current_revision(
    reminders, settings
):
    s = reminders
    app, graph, handoffs = build(s, settings)
    registry = handoffs.registry
    template = next(m for m in built_in_manifests() if m.plugin_id == "plugin.aris.quick_reminder")
    manifest = template.model_copy(
        update={
            "plugin_id": "plugin.fixture.reminder",
            "provided_tools": ("plugin.fixture.reminder.run",),
            "parameters": (
                template.parameters[0],
                template.parameters[1].model_copy(update={"choices": ()}),
            ),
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

    def change(revision, state):
        with s.manager.sessions.begin() as db:
            return registry.change(
                db,
                context(s.admin),
                ChangeReadWorkflowState(
                    plugin_id=manifest.plugin_id, expected_revision=revision, state=state
                ),
            )

    with TestClient(app) as client:
        login(client)
        response = prepare(client, manifest.plugin_id)
        assert response.status_code == 200, response.text
        token = response.json()["proposals"][0]["token"]
        pending = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reminder", "parameters": {"token": token}},
            "workflow-disable-before-save",
        )
        assert pending.status_code == 202, pending.text
        data = pending.json()["outcome"]
        change(1, "disabled")
        confirm = post(
            client,
            "/internal/commands/" + data["command_id"] + "/confirm",
            {"proof": data["proof"]},
            "workflow-disabled-confirm",
        )
        assert confirm.status_code == 202, confirm.text
        outcome = graph.worker.run_once()
        assert outcome.state == "failed"
        assert count(s, ReminderRow) == 0
        change(2, "enabled")
        with pytest.raises(DomainError) as changed, s.manager.sessions.begin() as db:
            handoffs.execute(db, execution(s), token)
        assert changed.value.code == "PLUGIN_CHANGED"
        for invalid in ("1", "0", "-5", "1.5", "015", "１００", "10081"):
            assert prepare(client, manifest.plugin_id, invalid).status_code == 422
        earliest = prepare(client, manifest.plugin_id, "2")
        assert earliest.status_code == 200, earliest.text
        earliest_grant = handoffs.signer.read(earliest.json()["proposals"][0]["token"])
        assert earliest_grant.reminder.due_at == s.clock[0] + timedelta(minutes=2)
        assert earliest_grant.expires_at == s.clock[0] + timedelta(minutes=1)
        response = prepare(client, manifest.plugin_id)
        assert response.status_code == 200, response.text
        token = response.json()["proposals"][0]["token"]
        assert handoffs.signer.read(token).source.revision == 3

        def save():
            with s.manager.sessions.begin() as db:
                return handoffs.execute(db, execution(s), token)

        engine = s.manager.sessions.kw["bind"]
        if engine.dialect.name == "postgresql":
            entered, release = Event(), Event()

            def pause(connection, cursor, statement, *args):
                if (
                    statement.lower().startswith("insert into personal_reminders")
                    and not entered.is_set()
                ):
                    entered.set()
                    assert release.wait(5)

            event.listen(engine, "before_cursor_execute", pause)
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    saving = pool.submit(save)
                    try:
                        assert entered.wait(5), saving.result(timeout=1)
                        disabling = pool.submit(change, 3, "disabled")
                        assert not disabling.done()
                    finally:
                        release.set()
                    assert saving.result(timeout=5).text == "Only my synthetic reminder"
                    disabling.result(timeout=5)
            finally:
                release.set()
                event.remove(engine, "before_cursor_execute", pause)
        else:
            save()
            change(3, "disabled")
        assert count(s, ReminderRow) == 1
        with pytest.raises(DomainError) as disabled, s.manager.sessions.begin() as db:
            handoffs.execute(db, execution(s), token)
        assert disabled.value.code == "PLUGIN_CHANGED" and count(s, ReminderRow) == 1
