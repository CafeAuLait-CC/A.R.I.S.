"""Idle warnings, authenticated DM actions and display feedback. No Slack network."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from aris.apps.api.main import create_app
from aris.core.access.schemas import ExternalSubject
from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError, TransportReceipt
from aris.interfaces.slack.assistant_contracts import BRIDGE_PREFIX
from aris.interfaces.slack.assistant_relay import SlackAssistantRelay
from aris.interfaces.slack.idle_reclaim import SlackIdleNoticeTransport
from aris.interfaces.slack.service import SlackService
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members
from tests.test_slack import signed
from tests.test_slack import slack_settings as slack_settings

SUBJECT = ExternalSubject(provider="slack", namespace="T111", external_id="U123")
RESULT = {"ok": True, "channel": "D123", "ts": "121212.111222"}
RECEIPT = TransportReceipt(channel_ref=RESULT["channel"], message_ref=RESULT["ts"])
FORM = "application/x-www-form-urlencoded"


def _args():
    return dict(
        target=SUBJECT,
        notice_id=uuid4(),
        node_id="ubcv",
        gpu_index=1,
        end_at=datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
        timezone="America/Vancouver",
        observation_seconds=900,
        grace_seconds=600,
    )


@pytest.fixture
def warning(slack_settings):
    messages = []

    def deliver(request):
        assert request.url.host == "slack.com"
        messages.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=RESULT)

    transport = SlackIdleNoticeTransport(slack_settings, transport=httpx.MockTransport(deliver))
    args = _args()
    assert transport.send(**args) == RECEIPT
    path, body = messages.pop()
    assert path == "/api/chat.postMessage"
    block = body["blocks"][-1]

    def payload(choice):
        button = next(b for b in block["elements"] if b["action_id"].endswith("." + choice))
        return {
            "team": {"id": "T111"},
            "user": {"id": "U123", "team_id": "T111"},
            "type": "block_actions",
            "trigger_id": "secret-trigger",
            "channel": {"id": "D123"},
            "response_url": "https://unused.example.test",
            "container": {"type": "message", "channel_id": "D123", "message_ts": RESULT["ts"]},
            "message": {"ts": RESULT["ts"]},
            "actions": [
                {
                    "type": "button",
                    "action_id": button["action_id"],
                    "block_id": block["block_id"],
                    "value": button["value"],
                }
            ],
        }

    return SimpleNamespace(
        args=args, body=body, transport=transport, messages=messages, payload=payload
    )


def test_warning_targets_only_the_owner_and_confirms_release(warning):
    body = warning.body
    assert body["channel"] == "U123" and not body["mrkdwn"] and not body["link_names"]
    assert not body["unfurl_media"] and not body["unfurl_links"]
    for text in [
        "ubcv · GPU 1",
        "15 分钟",
        "10 分钟",
        "06:00:00",
        "America/Vancouver",
        "不会停止程序",
    ]:
        assert text in body["text"]
    keep, extend, release = body["blocks"][1]["elements"]
    assert [b["text"]["text"] for b in (keep, extend, release)] == [
        "仍在使用",
        "延长宽限",
        "立即释放",
    ]
    assert "confirm" not in keep and "confirm" not in extend
    assert release["confirm"]["style"] == "danger"
    assert "ubcv · GPU 1" in release["confirm"]["text"]["text"]


@pytest.mark.parametrize(
    "changes",
    [
        {"external_id": "D123"},
        {"external_id": "C123"},
        {"external_id": "G123"},
        {"namespace": "TOTHER"},
        {"provider": "other"},
    ],
)
def test_never_send_to_a_channel_or_another_workspace(warning, changes):
    with pytest.raises(NotificationDeliveryError, match="SLACK_RECIPIENT_INVALID"):
        warning.transport.send(**{**warning.args, "target": SUBJECT.model_copy(update=changes)})
    assert not warning.messages


def test_untrusted_node_is_plain_text_with_no_slack_mentions(warning):
    warning.transport.send(**{**warning.args, "node_id": "<!channel>"})
    ((_, body),) = warning.messages
    assert "&lt;!channel&gt;" in body["text"]
    assert body["blocks"][0]["text"]["type"] == "plain_text"


@pytest.mark.parametrize(
    "status,receipt",
    [
        (500, RESULT),
        (200, {**RESULT, "ok": False}),
        (200, {**RESULT, "channel": "C123"}),
        (200, {**RESULT, "ts": None}),
        (200, {"ok": True}),
    ],
)
def test_missing_or_uncertain_receipt_never_counts_as_delivery(slack_settings, status, receipt):
    def respond(request):
        return httpx.Response(status, json=receipt)

    with pytest.raises(NotificationDeliveryError) as caught:
        SlackIdleNoticeTransport(slack_settings, transport=httpx.MockTransport(respond)).send(
            **_args()
        )
    assert caught.value.outcome_unknown


def _click(service, payload, tamper=False):
    body = urlencode({"payload": json.dumps(payload)}).encode()
    headers = signed(body, FORM)
    return service.event(
        body + b" " if tamper else body,
        FORM,
        headers["X-Slack-Request-Timestamp"],
        headers["X-Slack-Signature"],
        "fixture-click",
    )


@pytest.mark.parametrize("choice", ["keep", "release", "extend"])
def test_signed_dm_passes_exact_identity_and_receipt_and_displays_after_ack(
    slack_settings, warning, choice
):
    calls = []

    def respond(**kwargs):
        calls.append(kwargs)
        return "ubcv · GPU 1 已处理"

    s = SlackService(None, slack_settings, None, slack_idle=SimpleNamespace(respond=respond))
    s.idle_transport = warning.transport
    result = _click(s, warning.payload(choice))
    assert calls == [
        dict(subject=SUBJECT, notice_id=warning.args["notice_id"], receipt=RECEIPT, choice=choice)
    ]
    assert result.payload == {"ok": True} and not warning.messages
    result.after_ack()
    ((path, body),) = warning.messages
    assert body["channel"] == "D123" and "已处理" in body["text"]
    if choice == "extend":
        assert path == "/api/chat.postMessage" and body["thread_ts"] == RESULT["ts"]
    else:
        assert path == "/api/chat.update" and body["ts"] == RESULT["ts"]
        assert len(body["blocks"]) == 1 and body["blocks"][0]["type"] == "section"


def test_rejects_tampered_wrong_team_mixed_buttons_and_mismatched_private_origin(
    slack_settings, warning
):
    s = SlackService(None, slack_settings, None, slack_idle=SimpleNamespace(respond=pytest.fail))
    payload = warning.payload("release")
    with pytest.raises(DomainError) as caught:
        _click(s, payload, True)
    assert caught.value.status == 401
    with pytest.raises(DomainError) as caught:
        _click(s, {**payload, "team": {"id": "TOTHER"}})
    assert caught.value.status == 403
    for field, mutations in [
        (
            "container",
            dict(channel_id="D999", message_ts="1.000000", type="view", is_ephemeral=True),
        ),
        ("user", dict(id="B123", team_id="TOTHER")),
        ("message", dict(ts="1.000000")),
        ("channel", dict(id="D999")),
        (
            "action",
            dict(
                type="other",
                block_id="other",
                value=str(uuid4()),
                action_id="aris.idle_reclaim.other",
            ),
        ),
    ]:
        for key, value in mutations.items():
            malformed = deepcopy(payload)
            dest = malformed["actions"][0] if field == "action" else malformed[field]
            dest[key] = value
            with pytest.raises(DomainError) as caught:
                _click(s, malformed)
            assert caught.value.status == 422
    for bad in [
        {"type": "view_submission"},
        {"actions": payload["actions"] * 2},
        {"channel": {"id": "C123"}, "container": {**payload["container"], "channel_id": "C123"}},
    ]:
        with pytest.raises(DomainError) as caught:
            _click(s, {**payload, **bad})
        assert caught.value.status == 422
    assert not warning.messages


def test_late_or_wrong_owner_response_cannot_edit_the_original_message(slack_settings, warning):
    views = []

    def deny(**kwargs):
        assert kwargs["subject"].external_id == "U999"
        raise DomainError("CONFLICT", "private error", 409)

    modal = SimpleNamespace(open_modal=lambda trigger, view: views.append(view))
    s = SlackService(None, slack_settings, None, modal, slack_idle=SimpleNamespace(respond=deny))
    s.idle_transport = warning.transport
    payload = warning.payload("keep")
    payload["user"]["id"] = "U999"
    result = _click(s, payload)
    assert not views
    result.after_ack()
    assert len(views) == 1 and "private error" not in str(views)
    assert not warning.messages


def test_failure_to_refresh_slack_after_commit_never_repeats_the_decision(
    slack_settings, warning, caplog
):
    decisions = []

    def respond(**kwargs):
        decisions.append(kwargs["choice"])
        return "已重新计时"

    def fail(request):
        raise httpx.ReadTimeout("private network detail")

    s = SlackService(None, slack_settings, None, slack_idle=SimpleNamespace(respond=respond))
    s.idle_transport = SlackIdleNoticeTransport(slack_settings, transport=httpx.MockTransport(fail))
    result = _click(s, warning.payload("keep"))
    assert decisions == ["keep"]
    result.after_ack()
    assert decisions == ["keep"] and "private network detail" not in caplog.text
    assert "SLACK_TRANSPORT_UNCERTAIN" in caplog.text


def test_signed_public_ingress_relays_to_portal_runtime_without_model_access(
    settings, portal, slack_settings, warning, monkeypatch
):
    _, graph, _, _ = portal
    calls = []

    class Runtime:
        async def start(self):
            calls.append("start")

        async def close(self):
            calls.append("close")

        def respond(self, **kwargs):
            calls.append(kwargs)
            return "已重新计时"

    app = create_app(
        settings,
        slack_settings,
        member_portal=graph.portal,
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        slack_idle=Runtime(),
    )

    def feedback(self, receipt, choice, text):
        calls.append((receipt, choice, text))

    monkeypatch.setattr(SlackIdleNoticeTransport, "feedback", feedback)
    body = urlencode({"payload": json.dumps(warning.payload("keep"))}).encode()
    with TestClient(app) as local:

        def relay(req):
            assert req.url.path == BRIDGE_PREFIX + "/events"
            assert req.content == body
            result = local.post(req.url.path, content=req.content, headers=req.headers)
            return httpx.Response(result.status_code, json=result.json())

        ingress = SlackService(None, slack_settings, None)
        ingress.assistant_relay = SlackAssistantRelay(
            "http://127.0.0.1:53387", httpx.MockTransport(relay)
        )
        assert _click(ingress, warning.payload("keep")).payload == {"ok": True}
        assert (
            local.post(
                BRIDGE_PREFIX + "/events", content=body + b"x", headers=signed(body, FORM)
            ).status_code
            == 401
        )
    assert calls == [
        "start",
        dict(subject=SUBJECT, notice_id=warning.args["notice_id"], receipt=RECEIPT, choice="keep"),
        (RECEIPT, "keep", "已重新计时"),
        "close",
    ]
