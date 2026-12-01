"""Signed Slack callbacks acknowledge saved questions and update only owner-visible views."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from aris.apps.api.main import create_app
from aris.core.access.models import User
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_transport import ModelTransport
from aris.interfaces.members.models import ModelPortal
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.assistant_contracts import BRIDGE_PREFIX, FORM_CALLBACK, RESULT_CALLBACK
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.schemas import ModalHandle
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import chat
from tests.test_model_workspace import models as models
from tests.test_slack import SIGNING_SECRET, signed


@pytest.fixture
def slack_models(models, portal, settings):
    m = models
    _, graph, _, _ = portal
    state = SimpleNamespace(
        ack=False, sent=[], opened=[], updated=[], gateway=None, slow=False, started=Event()
    )

    class Publisher:
        def open_modal(self, trigger, view):
            assert state.ack
            state.opened.append(view)
            return ModalHandle("VFIXTURE")

        def update_modal(self, handle, view):
            raise AssertionError("Only the per-run external ID may update a result")

        def update_external_modal(self, external_id, view):
            assert state.ack and external_id == view["external_id"]
            state.updated.append(view)

    async def respond(request):
        assert state.ack
        body = json.loads(request.content)
        state.sent.append(body)
        if state.slow:
            state.started.set()
            await asyncio.sleep(60)
        with m.manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(ModelRunRow)) > 0
        return httpx.Response(200, json=chat("Saved answer <!channel> <@UOTHER> & raw text"))

    transport = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    executor = ModelExecutor(m.service, FunctionalReadRuntime(()), ModelTransport(transport))
    gateway = SlackAssistant(
        m.service,
        executor,
        Publisher(),
        team_id="TDEMO",
        user_ids=("UMEMBER", m.actor.subject.external_id),
        portal_url="https://platform.example.test/#models",
    )
    model_portal = ModelPortal(graph.portal.login, m.service, executor)
    app = create_app(
        settings,
        SlackSettings(
            _env_file=None,
            team_id="TDEMO",
            signing_secret=SIGNING_SECRET,
            bot_token="fixture-slack-key",
        ),
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
        model_workspace=model_portal,
        slack_assistant=gateway,
    )

    class AckProbe:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            async def probe(message):
                await send(message)
                if message["type"] == "http.response.body":
                    state.ack = True

            await self.inner(scope, receive, probe)

    with TestClient(AckProbe(app)) as client:
        yield SimpleNamespace(m=m, client=client, state=state, gateway=gateway, executor=executor)
    asyncio.run(transport.aclose())


def slash(s, text="ask", user="UMEMBER", **header_changes):
    body = urlencode(
        {
            "team_id": "TDEMO",
            "user_id": user,
            "command": "/gpu",
            "text": text,
            "trigger_id": "fixture-trigger",
        }
    ).encode()
    s.state.ack = False
    return s.client.post(
        BRIDGE_PREFIX + "/commands",
        content=body,
        headers={**signed(body, "application/x-www-form-urlencoded"), **header_changes},
    )


def payload(view, values=None, *, user="UMEMBER", kind="view_submission", **changes):
    return {
        "type": kind,
        "team": {"id": "TDEMO"},
        "user": {"id": user},
        "view": {
            "id": "VFIXTURE",
            "callback_id": view["callback_id"],
            "private_metadata": view["private_metadata"],
            "state": {"values": values or {}},
        },
        **changes,
    }


def submit(s, body):
    raw = urlencode({"payload": json.dumps(body)}).encode()
    s.state.ack = False
    return s.client.post(
        BRIDGE_PREFIX + "/events",
        content=raw,
        headers=signed(raw, "application/x-www-form-urlencoded"),
    )


def fields(s, prompt="Hello", purpose="resources"):
    return {
        "connection": {"connection": {"selected_option": {"value": str(s.m.connection.id)}}},
        "purpose": {"purpose": {"selected_option": {"value": purpose}}},
        "prompt": {"prompt": {"value": prompt}},
    }


@pytest.mark.parametrize("purpose", ["resources", "chat", "vega", "lyra", "nova"])
def test_signed_form_ack_precedes_inference_and_same_submission_never_calls_twice(
    slack_models, purpose
):
    s = slack_models
    response = slash(s, "chat" if purpose == "chat" else "ask Hello")
    assert response.status_code == 200 and len(s.state.opened) == 1 and not s.state.sent
    form = s.state.opened[-1]
    assert form["callback_id"] == FORM_CALLBACK
    purpose_options = next(block for block in form["blocks"] if block.get("block_id") == "purpose")
    assert {item["value"] for item in purpose_options["element"]["options"]} == {
        "resources",
        "chat",
        "vega",
        "lyra",
        "nova",
    }
    body = payload(form, fields(s, purpose=purpose))
    response = submit(s, body)
    assert response.status_code == 200 and response.json()["response_action"] == "update"
    assert response.json()["view"]["callback_id"] == "aris.assistant.wait"
    result = s.state.updated[-1]
    assert result["callback_id"] == RESULT_CALLBACK and len(s.state.sent) == 1
    answer = result["blocks"][0]["text"]
    assert answer["type"] == "plain_text" and "<!channel>" in answer["text"]
    assert "tools" not in s.state.sent[-1]
    if purpose == "chat":
        assert "general conversation mode" in json.dumps(s.state.sent[-1])
    elif purpose != "resources":
        assert "fixed to " + purpose.title() in json.dumps(s.state.sent[-1])
    duplicate = submit(s, body)
    assert duplicate.status_code == 200 and len(s.state.sent) == 1
    with s.m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 1
    continued = submit(s, payload(result))
    assert continued.status_code == 200
    followup = continued.json()["view"]
    assert followup["callback_id"] == FORM_CALLBACK
    assert (
        submit(
            s,
            payload(
                followup,
                {
                    "prompt": {"prompt": {"value": "Repeat my earlier question"}},
                    "purpose": {
                        "purpose": {
                            "selected_option": {"value": "chat" if purpose != "chat" else "nova"}
                        }
                    },
                },
            ),
        ).status_code
        == 200
    )
    assert len(s.state.sent) == 2
    assert "Hello" in json.dumps(s.state.sent[-1])
    with s.m.manager.sessions() as db:
        rows = db.scalars(select(ModelRunRow).order_by(ModelRunRow.turn_index)).all()
        assert rows[0].conversation_id == rows[1].conversation_id
        assert rows[1].context_turns == 1
        assert all(
            json.loads(row.result_details).get("purpose", "resources") == purpose for row in rows
        )


def test_signature_scope_current_identity_and_cross_user_status_are_not_replaceable(slack_models):
    s = slack_models
    assert slash(s, **{"X-Slack-Signature": "v0=" + "0" * 64}).status_code == 401
    assert slash(s, user="UUNLISTED").status_code == 403
    assert not s.state.opened
    assert slash(s).status_code == 200
    form = s.state.opened[-1]
    assert submit(s, payload(form, fields(s))).status_code == 200
    result = s.state.updated[-1]
    assert submit(s, payload(result, user=s.m.actor.subject.external_id)).status_code == 404
    with s.m.manager.sessions.begin() as db:
        db.execute(update(User).where(User.id == str(s.m.member)).values(status="suspended"))
    assert submit(s, payload(result)).status_code == 403
    assert len(s.state.sent) == 1


def test_private_bridge_accepts_only_exact_assistant_operations(slack_models):
    s = slack_models
    assert slash(s, "status").status_code == 404
    assert s.client.get(BRIDGE_PREFIX + "/members.js").status_code == 404
    bad = payload({"callback_id": "aris.command.confirmation", "private_metadata": "{}"})
    assert submit(s, bad).status_code == 404
    assert not s.state.sent and not s.state.opened


def test_stop_cancels_only_the_current_owners_inflight_answer_without_repeating_inference(
    slack_models,
):
    s = slack_models
    assert slash(s).status_code == 200
    body = payload(s.state.opened[-1], fields(s))
    s.state.slow = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(submit, s, body)
        assert s.state.started.wait(5)
        waiting = s.state.updated[-1]
        run_id = json.loads(waiting["private_metadata"])["run_id"]
        stop = payload(
            waiting,
            kind="block_actions",
            actions=[{"action_id": "aris.assistant.stop", "value": run_id}],
        )
        assert submit(s, stop).status_code == 200
        assert future.result(timeout=5).status_code == 200
    assert len(s.state.sent) == 1
    assert "stopped" in s.state.updated[-1]["blocks"][0]["text"]["text"]
    with s.m.manager.sessions() as db:
        assert db.scalar(select(ModelRunRow.state)) == "cancelled"


def test_changed_private_connection_and_forged_metadata_are_form_errors_without_inference(
    slack_models,
):
    s = slack_models
    assert slash(s).status_code == 200
    form = s.state.opened[-1]
    private = s.m.service.save_connection(
        s.m.actor, s.m.request.model_copy(update={"connection_id": uuid4(), "shared": False})
    )
    forged = fields(s)
    forged["connection"]["connection"]["selected_option"]["value"] = str(private.id)
    denied = submit(s, payload(form, forged))
    assert denied.status_code == 200 and denied.json()["response_action"] == "errors"
    body = payload(form, fields(s))
    meta = json.loads(body["view"]["private_metadata"])
    meta["owner_id"] = str(s.m.admin)
    body["view"]["private_metadata"] = json.dumps(meta)
    assert submit(s, body).json()["response_action"] == "errors"
    assert not s.state.sent
    with s.m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 0


def test_native_ingress_relays_only_signed_assistant_requests_and_keeps_fixed_commands(
    slack_models, settings, monkeypatch
):
    from aris.interfaces.slack.assistant_relay import SlackAssistantRelay

    s = slack_models
    forwarded = []

    def peer(request):
        forwarded.append(request.url.path)
        response = s.client.post(
            request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(
            response.status_code,
            content=response.content,
            headers={"Content-Type": "application/json"},
        )

    original = SlackAssistantRelay.forward

    def local_forward(self, *args, **kwargs):
        return original(
            SlackAssistantRelay(self.origin, httpx.MockTransport(peer)), *args, **kwargs
        )

    monkeypatch.setattr(SlackAssistantRelay, "forward", local_forward)
    native = create_app(
        settings,
        SlackSettings(
            _env_file=None,
            team_id="TDEMO",
            signing_secret=SIGNING_SECRET,
            bot_token="fixture-slack-key",
            assistant_relay_url="http://127.0.0.1:53387",
        ),
    )
    with TestClient(native) as client:
        body = urlencode(
            {
                "team_id": "TDEMO",
                "user_id": "UMEMBER",
                "command": "/gpu",
                "text": "ask Hello",
                "trigger_id": "fixture-trigger",
            }
        ).encode()
        s.state.ack = False
        response = client.post(
            "/slack/commands",
            content=body,
            headers=signed(body, "application/x-www-form-urlencoded"),
        )
        assert response.status_code == 200 and len(s.state.opened) == 1
        assert forwarded == [BRIDGE_PREFIX + "/commands"]
        bad = client.post(
            "/slack/commands",
            content=body + b"tampered",
            headers=signed(body, "application/x-www-form-urlencoded"),
        )
        assert bad.status_code == 401 and len(forwarded) == 1
        status = urlencode(
            {"team_id": "TDEMO", "user_id": "UMEMBER", "command": "/gpu", "text": "status"}
        ).encode()
        assert (
            client.post(
                "/slack/commands",
                content=status,
                headers=signed(status, "application/x-www-form-urlencoded"),
            ).status_code
            == 200
        )
        assert len(forwarded) == 1 and not s.state.sent
