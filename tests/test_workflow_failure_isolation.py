"""An unavailable declaration must not stop the native telemetry or resource endpoints."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from aris.core.commands.models import CommandRecord
from aris.core.contracts import DomainError
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.modules.vega.models import AgentMessage, Node
from aris.plugins.host import ReadWorkflowHost
from aris.plugins.registry_models import ReadWorkflowRow
from aris.plugins.registry_service import ReadWorkflowRegistry
from tests.test_member_portal_api import WORKSPACE_READ_PATH, login, members, portal, post
from tests.test_telemetry import batch, status
from tests.test_telemetry import post as telemetry
from tests.test_workflow_registry import context, count, request

__all__ = ["members", "portal"]


@pytest.mark.parametrize("portal", [True], indirect=True)
@pytest.mark.parametrize("failure", ("invalid_manifest", "unavailable", "unexpected"))
def test_native_ingest_and_status_continue_after_optional_workflow_failures(
    portal, monkeypatch, failure
):
    app, _, manager, admin = portal
    registry = ReadWorkflowRegistry(manager.sessions, manager.administration.namespace)
    with manager.sessions.begin() as db:
        original = registry.change(db, context(admin), request())
    if failure == "invalid_manifest":
        with manager.sessions.begin() as db:
            db.execute(
                update(ReadWorkflowRow)
                .where(ReadWorkflowRow.plugin_id == original.manifest.plugin_id)
                .values(manifest='{"private-fixture-marker": "not a valid declaration"}')
            )
        payload = {"intent": "read_workflow_catalog"}
    else:

        def fail(self, *args, **kwargs):
            if failure == "unavailable":
                raise DomainError("PLUGIN_UNAVAILABLE", "Workflow temporarily unavailable", 503)
            raise RuntimeError("private-fixture-marker must never be returned")

        monkeypatch.setattr(ReadWorkflowHost, "execute", fail)
        payload = {
            "intent": "read_workflow",
            "request": {
                "plugin_id": original.manifest.plugin_id,
                "version": original.manifest.version,
                "fingerprint": original.fingerprint,
            },
        }
    with TestClient(app, raise_server_exceptions=False) as client:
        login(client)
        first = batch(seq=1, compute_processes=0)
        assert telemetry(client, first).status_code == 200
        broken = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert broken.status_code == (500 if failure == "unexpected" else 503)
        assert "private-fixture-marker" not in broken.text
        second = batch(seq=2, compute_processes=0)
        assert telemetry(client, second).status_code == 200
        # Original duplicate acknowledgements and status remain available after failure.
        assert telemetry(client, second).status_code == 200
        facts = status(client)
        node = next(item for item in facts["nodes"] if item["node_id"] == "node-a")
        assert node["status"] == "ONLINE"
        assert node["gpus"][0]["observed_state"] == "idle"
        assert node["gpus"][0]["availability"] == "not_evaluated"
        assert client.get("/health/ready").status_code == 200
        repeated = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert repeated.status_code == broken.status_code
    with manager.sessions() as db:
        assert db.get(Node, "node-a").last_seq == 2
        assert set(db.scalars(select(AgentMessage.message_id))) == {
            first["message_id"],
            second["message_id"],
        }
    assert count(manager.sessions, CommandRecord) == 0
