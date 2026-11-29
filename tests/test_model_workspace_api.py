"""The model surface uses the existing session, same-origin and per-owner transport."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from aris.apps.api.main import create_app
from aris.intelligence.credential_vault import PrivateModelVault
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_transport import ModelTransport
from aris.interfaces.members.models import MODEL_MEDIA_TYPE, ModelPortal
from aris.interfaces.slack.config import SlackSettings
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import ADMIN_TOKEN, MEMBER_TOKEN, issue, register
from tests.test_member_portal_core import members as members


@pytest.fixture
def model_app(portal, settings, tmp_path):
    _, graph, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    service = ModelWorkspaceService(
        manager.sessions,
        graph.portal.login.namespace,
        PrivateModelVault(tmp_path / "models", create=True),
        clock=graph.portal.login.clock,
    )
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(
            200,
            json={
                "id": "fixture-answer",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "Fixture answer"},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    executor = ModelExecutor(service, FunctionalReadRuntime(()), ModelTransport(client))
    models = ModelPortal(graph.portal.login, service, executor)
    app = create_app(
        settings,
        SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id=""),
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
        model_workspace=models,
    )
    with TestClient(app) as browser:
        yield browser, executor, sent
    asyncio.run(client.aclose())


def login(client, credential=ADMIN_TOKEN):
    response = client.post(
        "/internal/members/login",
        json={"credential": credential, "remember": False},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200, response.text
    response = client.get("/internal/members/session")
    assert response.status_code == 200
    return {
        "Origin": "http://testserver",
        "X-CSRF-Token": response.json()["csrf_token"],
        "Accept": MODEL_MEDIA_TYPE,
    }


def save(client, headers, *, shared=True):
    return client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "save_connection",
            "request": {
                "connection_id": str(uuid4()),
                "expected_version": 0,
                "label": "Shared API",
                "shared": shared,
                "configuration": {
                    "protocol": "chat_completions",
                    "base_url": "https://models.invalid/v1",
                    "model": "fixture",
                },
                "credential": "private-fixture-provider-key",
            },
        },
    )


def test_model_transport_requires_cookie_same_origin_csrf_and_strict_input(model_app):
    client, _, _ = model_app
    url = "/internal/members/general"
    response = client.post(
        url,
        headers={"Origin": "http://testserver", "Accept": MODEL_MEDIA_TYPE},
        json={"action": "connections"},
    )
    assert response.status_code == 401
    headers = login(client)
    assert client.get("/internal/members/session").json()["model_workspace_available"] is True
    bad = {**headers, "X-CSRF-Token": "bad"}
    assert client.post(url, headers=bad, json={"action": "connections"}).status_code == 403
    bad = {**headers, "Origin": "https://other.invalid"}
    assert client.post(url, headers=bad, json={"action": "connections"}).status_code == 403
    response = client.post(url, headers=headers, json={"action": "usage", "owner_id": str(uuid4())})
    assert response.status_code == 422
    response = client.post(url + "?unexpected=1", headers=headers, json={"action": "connections"})
    assert response.status_code == 422


def test_model_member_cannot_manage_keys_or_read_workspace_usage(model_app):
    client, _, _ = model_app
    headers = login(client)
    saved = save(client, headers)
    assert saved.status_code == 200 and "private-fixture-provider-key" not in saved.text
    headers = login(client, MEMBER_TOKEN)
    response = client.post(
        "/internal/members/general", headers=headers, json={"action": "connections"}
    )
    assert response.status_code == 200 and not response.json()["can_manage_shared"]
    assert response.json()["connections"][0]["configuration"] is None
    assert save(client, headers).status_code == 403
    response = client.post(
        "/internal/members/general", headers=headers, json={"action": "usage", "scope": "workspace"}
    )
    assert response.status_code == 403


def test_model_answer_survives_refresh_and_duplicate_http_submission(model_app):
    client, executor, sent = model_app
    headers = login(client)
    connection = save(client, headers).json()
    headers = login(client, MEMBER_TOKEN)
    body = {
        "action": "ask",
        "request": {
            "connection_id": connection["id"],
            "client_request_id": str(uuid4()),
            "prompt": "Question",
        },
    }
    response = client.post("/internal/members/general", headers=headers, json=body)
    assert response.status_code == 200
    run = response.json()

    async def wait():
        await asyncio.gather(*tuple(executor._tasks.values()))

    client.portal.call(wait)
    response = client.post(
        "/internal/members/general", headers=headers, json={"action": "run", "run_id": run["id"]}
    )
    assert response.status_code == 200 and response.json()["state"] == "completed"
    assert response.json()["answer"] == "Fixture answer"
    duplicate = client.post("/internal/members/general", headers=headers, json=body)
    assert duplicate.status_code == 200 and duplicate.json()["id"] == run["id"]
    assert len(sent) == 1
    refreshed = client.post(
        "/internal/members/general", headers=headers, json={"action": "connections"}
    )
    assert refreshed.json()["recent_runs"][0]["id"] == run["id"]
    headers = login(client)
    assert (
        client.post(
            "/internal/members/general",
            headers=headers,
            json={"action": "run", "run_id": run["id"]},
        ).status_code
        == 404
    )
