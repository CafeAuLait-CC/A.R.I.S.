"""The signed local command guide never runs a domain read or an upstream call."""

from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from aris.core.contracts import DomainError
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.service import SlackService
from tests.test_slack import SIGNING_SECRET, signed


def unavailable(*args, **kwargs):
    pytest.fail("A command guide must not query a domain, database or provider")


def service():
    return SlackService(
        unavailable,
        SlackSettings(
            _env_file=None,
            signing_secret=SIGNING_SECRET,
            bot_token="fixture-slack-key",
            team_id="T111",
        ),
        SimpleNamespace(status=unavailable),
    )


def send(target, text, **changes):
    body = urlencode(
        {"team_id": "T111", "user_id": "U111", "command": "/gpu", "text": text, **changes}
    ).encode()
    headers = signed(body, "application/x-www-form-urlencoded")
    return target.command(
        body,
        headers["X-Slack-Request-Timestamp"],
        headers["X-Slack-Signature"],
        "fixture-guide",
    )


@pytest.mark.parametrize(
    "enabled", ("none", "reservations", "usage", "assistant", "direct", "relay")
)
def test_guide_shows_only_wired_features_without_running_them(enabled):
    target = service()
    if enabled == "reservations":
        target.reservation_queries = target.reservation_drafts = SimpleNamespace()
    if enabled == "usage":
        target.usage_queries = SimpleNamespace()
    if enabled in {"assistant", "direct"}:
        target.assistant = SimpleNamespace(
            direct=SimpleNamespace() if enabled == "direct" else None
        )
    if enabled == "relay":
        target.assistant_relay = SimpleNamespace(forward=unavailable)
    result = send(target, "help")
    text = result.payload["text"]
    assert result.payload["response_type"] == "ephemeral" and result.after_ack is None
    assert "/gpu status" in text and "/gpu help" in text
    assert ("/gpu mine" in text) == (enabled == "reservations")
    assert ("/gpu reserve" in text) == (enabled == "reservations")
    assert ("/gpu usage" in text) == (enabled == "usage")
    assert ("/gpu ask" in text) == (enabled in {"assistant", "direct", "relay"})
    assert ("/gpu stop" in text) == (enabled in {"direct", "relay"})
    assert "尚未上线" not in text and len(text.encode()) < 3000
    unknown = send(target, "unknown command").payload["text"]
    assert unknown.endswith(text) and "未识别" in unknown and "尚未上线" not in unknown


def test_guide_preserves_original_signature_workspace_and_private_bridge_boundaries():
    target = service()
    assert send(target, "帮助").payload == send(target, "?").payload
    with pytest.raises(DomainError) as workspace:
        send(target, "help", team_id="TOTHER")
    assert workspace.value.status == 403
    body = urlencode(
        {"team_id": "T111", "user_id": "U111", "command": "/gpu", "text": "help"}
    ).encode()
    headers = signed(body, "application/x-www-form-urlencoded")
    with pytest.raises(DomainError) as signature:
        target.command(
            body + b"tampered",
            headers["X-Slack-Request-Timestamp"],
            headers["X-Slack-Signature"],
            "bad-guide",
        )
    assert signature.value.status == 401
    with pytest.raises(DomainError) as bridge:
        target.command(
            body,
            headers["X-Slack-Request-Timestamp"],
            headers["X-Slack-Signature"],
            "private-guide",
            assistant_only=True,
        )
    assert bridge.value.status == 404
