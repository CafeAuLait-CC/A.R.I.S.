"""Unsaved query trials preserve registrations and use current administrator authority."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from aris.core.access.models import User
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.models import CommandRecord
from aris.core.contracts import DomainError
from aris.interfaces.members.workflows import workflow_read
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.plugins.builtins import built_in_manifests
from aris.plugins.host import ReadWorkflowHost
from aris.plugins.registry_models import ReadWorkflowHistoryRow, ReadWorkflowRow
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.trial import TrialReadWorkflow
from tests.test_member_portal_api import (
    MEMBER_TOKEN,
    WORKSPACE_READ_PATH,
    issue,
    login,
    members,
    portal,
    post,
    register,
)
from tests.test_read_task_plan import Output, runtime
from tests.test_read_workflow_plugins import definition
from tests.test_workflow_registry import context, count, request

__all__ = ["members", "portal"]


@pytest.mark.parametrize("registered", (False, True))
def test_unsaved_and_disabled_trials_query_as_owner_without_changing_registration(
    members, registered
):
    manager, admin, subject, clock = members
    service = ReadWorkflowRegistry(
        manager.sessions, manager.administration.namespace, clock=lambda: clock[0]
    )
    actor = ExternalCommandActor(subject=subject, request_id="fixture-trial")
    original = definition()
    if registered:
        with manager.sessions.begin() as db:
            service.change(db, context(admin), request(original, enabled=False))
    before = service.management(actor)
    seen = []

    def read(current, query):
        seen.append((current.subject, query.node_id))
        return Output(value="Own trial fact")

    host = ReadWorkflowHost(runtime(read), approved_capabilities=frozenset(original.permissions))
    changed = original.model_copy(update={"name": "Unsaved edited declaration"})
    result = workflow_read(
        host,
        actor,
        {
            "intent": "read_workflow_trial",
            "request": {
                "manifest_json": changed.model_dump_json(),
                "parameters": {"node_id": "node-b"},
            },
        },
        registry=service,
    )
    assert result.kind == "declaration_trial" and result.result.state == "completed"
    assert result.result.fingerprint == changed.fingerprint
    assert result.result.tasks[0].fact.facts == {"value": "Own trial fact"}
    assert seen == [(subject, "node-b")]
    assert service.management(actor) == before
    assert count(manager.sessions, ReadWorkflowRow) == int(registered)
    assert count(manager.sessions, ReadWorkflowHistoryRow) == int(registered)
    assert count(manager.sessions, CommandRecord) == 0
    with pytest.raises(DomainError):
        service.trial_declaration(
            actor,
            TrialReadWorkflow(
                manifest_json=changed.model_dump_json(), parameters={"owner_id": "other"}
            ),
            host.runtime,
        )
    preview = next(m for m in built_in_manifests() if m.plugin_id == "plugin.aris.quick_reminder")
    with pytest.raises(DomainError) as denied:
        service.trial_declaration(
            actor, TrialReadWorkflow(manifest_json=preview.model_dump_json()), host.runtime
        )
    assert denied.value.code == "PLUGIN_TRIAL_QUERY_ONLY" and seen == [(subject, "node-b")]


def test_trial_discards_facts_if_administrator_is_revoked_during_read(members):
    manager, admin, subject, _ = members
    service = ReadWorkflowRegistry(manager.sessions, manager.administration.namespace)
    actor = ExternalCommandActor(subject=subject, request_id="fixture-trial-revoked")

    def read(current, query):
        assert current.subject == subject
        with manager.sessions.begin() as db:
            db.execute(update(User).where(User.id == str(admin)).values(status="suspended"))
        return Output(value="Never return after revocation")

    with pytest.raises(DomainError) as denied:
        service.trial_declaration(
            actor, TrialReadWorkflow(manifest_json=definition().model_dump_json()), runtime(read)
        )
    assert denied.value.status == 403
    assert count(manager.sessions, ReadWorkflowRow) == count(manager.sessions, CommandRecord) == 0


@pytest.mark.parametrize("portal", [True], indirect=True)
def test_original_authenticated_general_transport_accepts_admin_trial_and_denies_member(portal):
    app, _, manager, admin = portal
    member = register(manager, admin)
    issue(manager, admin, member)
    manifest = built_in_manifests()[0]
    payload = {
        "intent": "read_workflow_trial",
        "request": {
            "manifest_json": manifest.model_dump_json(),
            "parameters": {"node_id": "node-a"},
        },
    }
    with TestClient(app) as client:
        login(client)
        response = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert response.status_code == 200, response.text
        result = response.json()
        assert (
            result["kind"] == "declaration_trial"
            and result["result"]["tasks"][0]["tool"] == "vega.hardware.general"
        )
        login(client, MEMBER_TOKEN)
        denied = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert denied.status_code == 403
    assert count(manager.sessions, ReadWorkflowRow) == count(manager.sessions, CommandRecord) == 0
