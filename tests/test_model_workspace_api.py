"""The model surface uses the existing session, same-origin and per-owner transport."""

import asyncio
import csv
import io
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from aris.apps.api.main import create_app
from aris.intelligence.credential_vault import PrivateModelVault
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_catalog import ModelCatalogService, ModelCatalogTransport
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_transport import ModelTransport
from aris.interfaces.members.models import MODEL_MEDIA_TYPE, ModelPortal
from aris.interfaces.slack.config import SlackSettings
from tests.test_chatgpt_oauth import signing_key as signing_key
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
        if request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": "fixture-directory", "display_name": "Directory model"}]}
            )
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
    models = ModelPortal(
        graph.portal.login,
        service,
        executor,
        catalogs=ModelCatalogService(service, ModelCatalogTransport(client)),
    )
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


def save(client, headers, *, shared=True, pricing=None):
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
                **({"pricing": pricing} if pricing is not None else {}),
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


def test_portal_role_explanation_uses_existing_session_and_renders_both_saved_steps(model_app):
    client, executor, sent = model_app
    headers = login(client)
    connection = save(client, headers).json()["id"]
    headers = login(client, MEMBER_TOKEN)
    body = {
        "action": "ask",
        "request": {
            "connection_id": connection,
            "client_request_id": str(uuid4()),
            "prompt": "Explain current resources and my reservation constraints",
            "role_dialogue": {},
        },
    }
    asked = client.post("/internal/members/general", headers=headers, json=body)
    assert (
        asked.status_code == 200
        and asked.json()["role_dialogue"]["settings"]["max_invocations"] == 6
    )
    run_id = asked.json()["id"]
    client.portal.call(executor.wait, UUID(run_id))
    saved = client.post(
        "/internal/members/general", headers=headers, json={"action": "run", "run_id": run_id}
    ).json()
    assert saved["state"] == "completed" and len(sent) == 2
    assert [step["role"] for step in saved["role_explanations"]] == ["vega", "nova"]
    assert all(
        step["answer_html"] == "<p>Fixture answer</p>\n" for step in saved["role_explanations"]
    )
    assert "Vega" in saved["answer_html"] and "Nova" in saved["answer_html"]
    assert "private-fixture-provider-key" not in str(saved)
    duplicate = client.post("/internal/members/general", headers=headers, json=body)
    assert duplicate.status_code == 200 and duplicate.json()["id"] == run_id and len(sent) == 2
    headers = login(client)
    assert (
        client.post(
            "/internal/members/general", headers=headers, json={"action": "run", "run_id": run_id}
        ).status_code
        == 404
    )


def test_provider_catalogue_uses_saved_admin_connection_without_inference_or_member_access(
    model_app,
):
    from sqlalchemy import func, select

    from aris.intelligence.model_records import ModelInvocationRow, ModelRunRow

    client, executor, sent = model_app
    headers = login(client)
    connection = save(client, headers).json()["id"]
    query = {
        "action": "connection_catalog",
        "request": {"connection_id": connection, "expected_version": 1},
    }
    result = client.post("/internal/members/general", headers=headers, json=query)
    assert result.status_code == 200 and result.json()["connection_id"] == connection
    assert result.json()["models"] == [{"id": "fixture-directory", "label": "Directory model"}]
    assert len(sent) == 1 and sent[0].method == "GET" and sent[0].url.path == "/v1/models"
    assert "private-fixture-provider-key" not in result.text
    invalid = {**query, "request": {**query["request"], "base_url": "https://other.invalid/v1"}}
    assert (
        client.post("/internal/members/general", headers=headers, json=invalid).status_code == 422
    )
    invalid = {**query, "request": {**query["request"], "expected_version": 2}}
    assert (
        client.post("/internal/members/general", headers=headers, json=invalid).status_code == 409
    )
    headers = login(client, MEMBER_TOKEN)
    assert client.post("/internal/members/general", headers=headers, json=query).status_code == 403
    assert len(sent) == 1
    with executor.service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 0
        assert db.scalar(select(func.count()).select_from(ModelInvocationRow)) == 0


def test_model_member_cannot_manage_keys_or_read_workspace_usage(model_app):
    client, _, _ = model_app
    headers = login(client)
    saved = save(
        client, headers, pricing={"input_usd_per_million": "2", "output_usd_per_million": "10"}
    )
    assert saved.status_code == 200 and "private-fixture-provider-key" not in saved.text
    assert saved.json()["pricing"]["input_usd_per_million"] == "2"
    budget = client.post(
        "/internal/members/general",
        headers=headers,
        json={"action": "save_daily_budget", "request": {"expected_version": 0, "settings": {}}},
    )
    assert budget.status_code == 200 and budget.json()["version"] == 1
    assert "totals" in budget.json()
    headers = login(client, MEMBER_TOKEN)
    response = client.post(
        "/internal/members/general", headers=headers, json={"action": "connections"}
    )
    assert response.status_code == 200 and not response.json()["can_manage_shared"]
    assert response.json()["connections"][0]["configuration"] is None
    assert "pricing" not in response.json()["connections"][0]
    assert save(client, headers).status_code == 403
    budget = client.post(
        "/internal/members/general", headers=headers, json={"action": "daily_budget"}
    )
    assert budget.status_code == 200 and not budget.json()["can_manage"]
    assert "totals" not in budget.json() and "in_progress" not in budget.json()
    assert (
        client.post(
            "/internal/members/general",
            headers=headers,
            json={
                "action": "save_daily_budget",
                "request": {"expected_version": 1, "settings": {}},
            },
        ).status_code
        == 403
    )
    for action in ("usage", "usage_export"):
        response = client.post(
            "/internal/members/general",
            headers=headers,
            json={"action": action, "scope": "workspace"},
        )
        assert response.status_code == 403


def test_model_usage_csv_reuses_authorized_period_and_never_exports_credentials(model_app, members):
    client, executor, sent = model_app
    headers = login(client)
    connection = save(client, headers).json()["id"]
    headers = login(client, MEMBER_TOKEN)
    asked = client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "ask",
            "request": {
                "connection_id": connection,
                "client_request_id": str(uuid4()),
                "prompt": "Synthetic usage export",
            },
        },
    )
    assert asked.status_code == 200

    async def wait():
        await asyncio.gather(*tuple(executor._tasks.values()))

    client.portal.call(wait)
    members[-1][0] += timedelta(seconds=1)
    now = members[-1][0]
    query = {
        "scope": "own",
        "start_at": (now - timedelta(minutes=1)).isoformat(),
        "end_at": now.isoformat(),
    }
    exported = client.post(
        "/internal/members/general", headers=headers, json={"action": "usage_export", **query}
    )
    assert exported.status_code == 200 and exported.headers["cache-control"] == "no-store", (
        exported.text
    )
    value = exported.json()
    assert value["filename"].startswith("aris-model-usage-own-") and value["content"].startswith(
        "\ufeff"
    )
    rows = list(csv.DictReader(io.StringIO(value["content"].lstrip("\ufeff"))))
    assert len(rows) == 2 and rows[0]["record_type"] == "total" and rows[1]["model"] == "fixture"
    assert rows[0]["attempts"] == "1" and rows[0]["known_input_tokens"] == "10"
    assert rows[0]["complete_cost_usd"] == "" and rows[0]["missing_cost_reports"] == "1"
    assert all(row["scope"] == "own" and row["end_utc"] == now.isoformat() for row in rows)
    assert (
        "private-fixture-provider-key" not in exported.text
        and "Synthetic usage export" not in exported.text
    )
    assert len(sent) == 1
    empty = client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "usage_export",
            **query,
            "end_at": (now - timedelta(seconds=2)).isoformat(),
        },
    )
    assert (
        list(csv.DictReader(io.StringIO(empty.json()["content"].lstrip("\ufeff"))))[0]["attempts"]
        == "0"
    )
    invalid = client.post(
        "/internal/members/general",
        headers=headers,
        json={"action": "usage_export", **query, "owner_id": str(uuid4())},
    )
    assert invalid.status_code == 422
    assert (
        client.post(
            "/internal/members/general",
            headers={**headers, "X-CSRF-Token": "bad"},
            json={"action": "usage_export"},
        ).status_code
        == 403
    )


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
    assert response.json()["answer_html"] == "<p>Fixture answer</p>\n"
    duplicate = client.post("/internal/members/general", headers=headers, json=body)
    assert duplicate.status_code == 200 and duplicate.json()["id"] == run["id"]
    assert len(sent) == 1
    refreshed = client.post(
        "/internal/members/general", headers=headers, json={"action": "connections"}
    )
    assert refreshed.json()["conversations"][0]["id"] == run["conversation_id"]
    conversation = client.post(
        "/internal/members/general",
        headers=headers,
        json={"action": "conversation", "conversation_id": run["conversation_id"]},
    )
    assert conversation.status_code == 200
    assert conversation.json()["runs"][0]["answer_html"] == "<p>Fixture answer</p>\n"
    usage_request = {"action": "conversation_usage", "conversation_id": run["conversation_id"]}
    usage = client.post("/internal/members/general", headers=headers, json=usage_request)
    assert usage.status_code == 200 and usage.json()["accepted_questions"] == 1
    assert usage.json()["totals"]["attempts"] == 1
    assert usage.json()["totals"]["known_input_tokens"] == 10
    assert usage.json()["totals"]["known_output_tokens"] == 3
    assert usage.json()["totals"]["missing_cost_reports"] == 1
    rename = {
        "action": "rename_conversation",
        "request": {
            "conversation_id": run["conversation_id"],
            "expected_version": conversation.json()["conversation"]["version"],
            "expected_title": conversation.json()["conversation"]["title"],
            "title": "Saved research",
        },
    }
    renamed = client.post("/internal/members/general", headers=headers, json=rename)
    assert renamed.status_code == 200 and renamed.json()["title"] == "Saved research"
    found = client.post(
        "/internal/members/general",
        headers=headers,
        json={"action": "conversations", "search": "research"},
    )
    assert found.status_code == 200 and [item["id"] for item in found.json()["items"]] == [
        run["conversation_id"]
    ]
    search = {"action": "conversations", "search": "Question", "include_prompts": True}
    by_question = client.post("/internal/members/general", headers=headers, json=search)
    assert by_question.status_code == 200 and by_question.json() == found.json()
    assert "Question" not in by_question.text
    invalid_scope = client.post(
        "/internal/members/general", headers=headers, json={**search, "include_prompts": "false"}
    )
    assert invalid_scope.status_code == 422
    date_query = {
        "action": "conversations",
        "updated_from": "2000-01-01T00:00:00Z",
        "updated_until": found.json()["items"][0]["updated_at"],
    }
    empty = client.post("/internal/members/general", headers=headers, json=date_query)
    assert empty.status_code == 200 and not empty.json()["items"]
    date_query.pop("updated_until")
    invalid = client.post("/internal/members/general", headers=headers, json=date_query)
    assert invalid.status_code == 422
    close = {
        "action": "close_conversation",
        "request": {"conversation_id": run["conversation_id"], "expected_version": 1},
    }
    ended = client.post("/internal/members/general", headers=headers, json=close)
    assert ended.status_code == 200 and ended.json()["ending"]["reason"] == "owner_ended"
    replay = client.post("/internal/members/general", headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()["answer"] == "Fixture answer"
    assert len(sent) == 1
    headers = login(client)
    assert client.post("/internal/members/general", headers=headers, json=rename).status_code == 404
    assert (
        client.post("/internal/members/general", headers=headers, json=usage_request).status_code
        == 404
    )
    assert client.post("/internal/members/general", headers=headers, json=close).status_code == 404
    assert (
        client.post(
            "/internal/members/general",
            headers=headers,
            json={"action": "run", "run_id": run["id"]},
        ).status_code
        == 404
    )


def test_chatgpt_routes_require_explicit_local_ack_and_keep_personal_connection_private(
    model_app, signing_key, tmp_path
):
    from aris.intelligence.chatgpt_local import ChatGPTLocal
    from tests.test_chatgpt_oauth import OAuthFixture

    client, executor, sent = model_app
    headers = login(client)
    service = executor.service
    owner = uuid4()
    oauth = OAuthFixture(tmp_path, signing_key)
    oauth.vault = oauth.service.vault = service.vault
    local = ChatGPTLocal(oauth.service)
    service.chatgpt = local
    response = client.post(
        "/internal/members/general", headers=headers, json={"action": "connections"}
    )
    connection = response.json()["chatgpt"]["connection_id"]
    with service.sessions() as db:
        from aris.core.access.schemas import ExternalSubject
        from aris.core.commands.gateway_schemas import ExternalCommandActor

        actor = ExternalCommandActor(
            subject=ExternalSubject(provider="slack", namespace="TDEMO", external_id="UADMIN"),
            request_id="fixture-personal",
        )
        owner = service.actor(db, actor)
    oauth.owner = owner
    start, query = oauth.start(connection_id=UUID(connection))
    oauth.finish(start, query)
    url = "/internal/members/general"
    assert client.post(url, headers=headers, json={"action": "chatgpt_start"}).status_code == 422
    assert (
        client.post(
            url, headers=headers, json={"action": "chatgpt_start", "local_browser": False}
        ).status_code
        == 422
    )
    catalog = client.post(url, headers=headers, json={"action": "chatgpt_catalog"})
    assert catalog.status_code == 200
    saved = client.post(
        url,
        headers=headers,
        json={
            "action": "chatgpt_select",
            "request": {"expected_version": 0, "model": "fixture-model-a"},
        },
    )
    assert saved.status_code == 200 and saved.json()["shared"] is False
    assert "access-one" not in saved.text and not sent
    member_headers = login(client, MEMBER_TOKEN)
    other = client.post(url, headers=member_headers, json={"action": "connections"})
    assert not other.json()["chatgpt"]["connected"]
    assert all(item["id"] != connection for item in other.json()["connections"])
    assert (
        client.post(
            url,
            headers=member_headers,
            json={
                "action": "chatgpt_select",
                "request": {"expected_version": 1, "model": "fixture-model-a"},
            },
        ).status_code
        == 409
    )
    headers = login(client)
    disconnected = client.post(url, headers=headers, json={"action": "chatgpt_disconnect"})
    assert disconnected.status_code == 200 and not disconnected.json()["connected"]
