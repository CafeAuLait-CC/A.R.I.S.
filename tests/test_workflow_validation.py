"""Declaration checks never install code, register commands or execute declared steps."""

import io
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from aris.apps.ops import workflow
from aris.core.access.models import User
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.models import CommandRecord
from aris.core.contracts import DomainError
from aris.plugins.builtins import WORKFLOW_CAPABILITIES, built_in_manifests
from aris.plugins.registry_models import ReadWorkflowHistoryRow, ReadWorkflowRow
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.validation import MAX_MANIFEST_BYTES, CheckReadWorkflow, check_workflow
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
from tests.test_workflow_registry import count

__all__ = ["members", "portal"]


def test_declaration_check_reports_bounded_problems_without_echoing_values_or_executing():
    original = built_in_manifests()[1]
    checked = check_workflow(original.model_dump_json().encode())
    assert checked.valid and checked.summary.fingerprint == original.fingerprint
    assert checked.summary.steps == 3 and not checked.summary.produces_proposals
    for data in (
        b'{"token":"private-value-not-for-errors"}',
        b'{"plugin_id":"a","plugin_id":"b"}',
        b"not JSON private-value-not-for-errors",
        b"[" * 1000 + b"]" * 1000,
        b" " * (MAX_MANIFEST_BYTES + 1),
    ):
        result = check_workflow(data)
        assert not result.valid and result.summary is None and 1 <= len(result.issues) <= 8
        assert "private-value-not-for-errors" not in result.model_dump_json()
    for changes in (
        {"compatible_sdk": 2},
        {"entry": "python:execute"},
        {"subscriptions": ["vega.sample"]},
        {"migrations": ["001.sql"]},
        {"permissions": ["identity.manage"]},
        {"max_calls": 9},
    ):
        value = original.model_dump(mode="json")
        value.update(changes)
        assert not check_workflow(json.dumps(value).encode()).valid
    for manifest in built_in_manifests():
        value = check_workflow(manifest.model_dump_json().encode())
        assert value.valid and value.summary.produces_proposals == any(
            p.endswith("_preview") for p in manifest.permissions
        )


def test_offline_workflow_cli_is_bounded_and_never_loads_database_settings(
    tmp_path, monkeypatch, capsys
):
    import sqlalchemy

    monkeypatch.setattr(
        sqlalchemy,
        "create_engine",
        lambda *a, **k: pytest.fail("Offline validation opened a database"),
    )
    monkeypatch.setenv("ARIS_DATABASE_URL", "invalid-database-configuration")
    monkeypatch.setenv("ARIS_READ_TOKEN", "invalid-credential")
    assert workflow.main(["schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert schema["properties"]["permissions"]["items"]["enum"] == sorted(WORKFLOW_CAPABILITIES)
    assert workflow.main(["example", "plugin.aris.node_status"]) == 0
    manifest = capsys.readouterr().out
    path = tmp_path / "declaration.json"
    path.write_text(manifest)
    before = path.read_bytes()
    assert workflow.main(["validate", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["valid"] and result["summary"]["plugin_id"] == "plugin.aris.node_status"
    assert path.read_bytes() == before
    monkeypatch.setattr(
        workflow.sys,
        "stdin",
        type("Input", (), {"buffer": io.BytesIO(b"x" * (MAX_MANIFEST_BYTES + 20))})(),
    )
    assert workflow.main(["validate", "-"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["valid"] and result["issues"][0]["field"] == "manifest_json"
    assert workflow.main(["validate", str(tmp_path / "missing.json")]) == 3
    output = capsys.readouterr()
    assert not output.out and json.loads(output.err)["error"]["code"] == "INPUT_UNAVAILABLE"


@pytest.mark.parametrize("portal", [True], indirect=True)
def test_portal_validation_requires_current_admin_and_leaves_registry_and_commands_unchanged(
    portal, monkeypatch
):
    import aris.plugins.registry_service as module

    app, graph, manager, admin = portal
    member = register(manager, admin)
    issue(manager, admin, member)
    manifest = built_in_manifests()[0].model_dump_json()
    payload = {"intent": "read_workflow_validation", "request": {"manifest_json": manifest}}
    with TestClient(app) as client:
        login(client)
        response = post(
            client, WORKSPACE_READ_PATH, payload, accept="application/vnd.aris.workspace+json"
        )
        assert response.status_code == 200 and response.json()["valid"]
        malformed = post(
            client,
            WORKSPACE_READ_PATH,
            {
                "intent": "read_workflow_validation",
                "request": {"manifest_json": '{"unexpected":"private-value-not-for-errors"}'},
            },
            accept="application/vnd.aris.workspace+json",
        )
        assert (
            malformed.status_code == 200
            and not malformed.json()["valid"]
            and "private-value-not-for-errors" not in malformed.text
        )
        assert all(
            count(manager.sessions, model) == 0
            for model in (ReadWorkflowRow, ReadWorkflowHistoryRow, CommandRecord)
        )
        login(client, MEMBER_TOKEN)
        assert (
            post(
                client, WORKSPACE_READ_PATH, payload, accept="application/vnd.aris.workspace+json"
            ).status_code
            == 403
        )
    service = ReadWorkflowRegistry(manager.sessions, manager.administration.namespace)
    subject = ExternalSubject(provider="slack", namespace="TDEMO", external_id="UADMIN")
    actor = ExternalCommandActor(subject=subject, request_id="fixture-validation-revoked")
    original = module.check_workflow

    def revoked(body):
        result = original(body)
        with manager.sessions.begin() as db:
            db.execute(update(User).where(User.id == str(admin)).values(status="suspended"))
        return result

    monkeypatch.setattr(module, "check_workflow", revoked)
    with pytest.raises(DomainError) as denied:
        service.check_declaration(actor, CheckReadWorkflow(manifest_json=manifest))
    assert denied.value.status == 403
