"""The native gateway forwards original signed bytes only over the explicit loopback bridge."""

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.responses import JSONResponse

from aris.core.contracts import DomainError
from aris.interfaces.members.public import PublicPortalBoundary, public_path_allowed
from aris.interfaces.slack.assistant_contracts import BRIDGE_PREFIX
from aris.interfaces.slack.assistant_relay import SlackAssistantRelay
from aris.interfaces.slack.config import SlackSettings


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.test",
        "http://localhost:53387",
        "http://127.0.0.1:80",
        "http://u:p@127.0.0.1:53387",
        "http://127.0.0.1:53387/path",
        "http://127.0.0.1:53387?secret=x",
    ],
)
def test_relay_rejects_nonexplicit_or_nonlocal_destinations(origin):
    with pytest.raises(ValidationError):
        SlackSettings(_env_file=None, assistant_relay_url=origin)
    with pytest.raises(ValidationError):
        SlackAssistantRelay(origin)


def test_relay_preserves_original_signed_bytes_and_bounds_upstream_replies():
    body = b"payload=%7B%22original%22%3Atrue%7D"
    seen = []

    def respond(request):
        seen.append(request)
        assert request.content == body
        assert request.headers["x-slack-signature"] == "v0=fixture"
        assert request.headers["x-slack-request-timestamp"] == "123"
        assert request.url == "http://127.0.0.1:53387" + BRIDGE_PREFIX + "/events"
        return httpx.Response(200, json={"ok": True})

    relay = SlackAssistantRelay("http://127.0.0.1:53387", httpx.MockTransport(respond))
    assert relay.forward(
        body, "123", "v0=fixture", "events", content_type="application/x-www-form-urlencoded"
    ).payload == {"ok": True}
    assert len(seen) == 1
    relay = SlackAssistantRelay(
        "http://127.0.0.1:53387",
        httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 65537)),
    )
    with pytest.raises(DomainError) as failed:
        relay.forward(
            body, "123", "v0=fixture", "events", content_type="application/x-www-form-urlencoded"
        )
    assert failed.value.code == "MODEL_UNAVAILABLE"


def test_private_bridge_is_not_a_public_browser_path_even_when_enabled():
    seen = []

    async def inner(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        seen.append(scope["path"])
        await JSONResponse({"ok": True})(scope, receive, send)

    path = BRIDGE_PREFIX + "/commands"
    assert not public_path_allowed("POST", path)
    app = PublicPortalBoundary(
        inner, "https://platform.example.test", 53387, slack_assistant_bridge=True
    )
    with TestClient(app, base_url="http://127.0.0.1:53387", client=("127.0.0.1", 1234)) as client:
        assert client.post(path).status_code == 200
        assert client.get(path).status_code in {403, 404}
        assert client.post(path, headers={"Host": "platform.example.test"}).status_code in {
            403,
            404,
        }
    with TestClient(app, base_url="http://127.0.0.1:53387", client=("10.0.0.1", 1234)) as client:
        assert client.post(path).status_code in {403, 404}
    assert seen == [path]
