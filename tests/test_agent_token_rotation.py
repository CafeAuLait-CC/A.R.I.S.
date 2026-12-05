"""An explicit old-token deadline never changes node identity or collector protocol."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.websockets import WebSocketDisconnect

from aris.apps.api.main import create_app
from aris.apps.composition.m2 import validate_m2_configuration
from aris.apps.composition.members import MemberRuntimeConfig, validate_member_configuration
from aris.core import identity
from aris.core.config import AgentCredential, Settings
from aris.core.contracts import DomainError
from aris.core.identity import require_agent, require_read
from aris.interfaces.commands.auth import UserTokenBinding
from aris.interfaces.slack.config import SlackSettings
from aris.modules.vega.live import LiveHub
from aris.modules.vega.live_api import send_controls
from aris.modules.vega.live_schemas import LiveFrame
from tests.resource_fixtures import resource_observation
from tests.test_heartbeat import beat, heartbeat
from tests.test_live import hello
from tests.test_m2_composition import config as m2_config
from tests.test_resource_telemetry import put, resource_batch
from tests.test_user_commands import subject

CURRENT = "fixture-current-agent-token-12345678901234567890"
PREVIOUS = "fixture-previous-agent-token-12345678901234567890"
READ = "fixture-independent-read-token-12345678901234567890"


def rotated(base=None, *, expires_at):
    data = base.model_dump(exclude={"agent_credentials"}) if base else {"read_token": READ}
    return Settings(
        _env_file=None,
        **data,
        agent_credentials={
            "agent-a": {
                "node_id": "node-a",
                "token": CURRENT,
                "previous_token": {"token": PREVIOUS, "expires_at": expires_at},
            },
            "agent-b": {"node_id": "node-b", "token": "other-node-token-1234567890"},
        },
    )


def test_rotation_configuration_and_all_reserved_credentials_keep_original_boundaries():
    deadline = datetime(2026, 12, 4, 19, tzinfo=UTC)
    settings = rotated(expires_at=deadline)
    assert len(settings.agent_tokens()) == 3
    old = AgentCredential(node_id="node-a", token=CURRENT)
    assert "previous_token" not in old.model_dump(mode="json")
    assert CURRENT not in repr(settings) and PREVIOUS not in repr(settings)
    for token in (CURRENT, PREVIOUS):
        require_agent(settings, "agent-a", "node-a", token, now=deadline - timedelta(seconds=1))
        with pytest.raises(DomainError) as wrong_node:
            require_agent(settings, "agent-a", "node-b", token, now=deadline - timedelta(seconds=1))
        assert wrong_node.value.status == 403
        with pytest.raises(DomainError):
            require_read(settings, "Bearer " + token)
    for token in (None, "wrong", "非法凭据", PREVIOUS):
        with pytest.raises(DomainError) as rejected:
            require_agent(settings, "agent-a", "node-a", token, now=deadline)
        assert rejected.value.status == 401 and PREVIOUS not in str(rejected.value)
    require_agent(settings, "agent-a", "node-a", CURRENT, now=deadline + timedelta(days=365))
    with pytest.raises(DomainError):
        require_agent(settings, "agent-b", "node-b", PREVIOUS, now=deadline - timedelta(seconds=1))
    with pytest.raises(ValueError, match="timezone"):
        require_agent(settings, "agent-a", "node-a", PREVIOUS, now=deadline.replace(tzinfo=None))
    # An equivalent non-UTC offset denotes the same exact expiry boundary.
    with pytest.raises(DomainError):
        require_agent(
            settings,
            "agent-a",
            "node-a",
            PREVIOUS,
            now=deadline.astimezone(timezone(timedelta(hours=5, minutes=30))),
        )
    for extra in (
        {"token": PREVIOUS, "expires_at": deadline.replace(tzinfo=None)},
        {"token": PREVIOUS},
        {"token": PREVIOUS, "expires_at": deadline, "renew": True},
    ):
        with pytest.raises(ValidationError):
            AgentCredential(node_id="node-a", token=CURRENT, previous_token=extra)
    for duplicate in (CURRENT, READ, "other-node-token-1234567890"):
        data = settings.model_dump()
        data["agent_credentials"]["agent-a"]["previous_token"]["token"] = duplicate
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **data)
    slack = SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token="")
    bound = UserTokenBinding(subject=subject("alice"), token=SecretStr(PREVIOUS))
    with pytest.raises(ValueError, match="reserved"):
        validate_m2_configuration(settings, slack, m2_config(user_tokens=(bound,)))
    with pytest.raises(ValueError, match="independent"):
        validate_m2_configuration(settings, slack, m2_config(confirmation_key=SecretStr(PREVIOUS)))
    common = dict(
        namespace={"provider": "slack", "namespace": bound.subject.namespace},
        node_ids=("node-a",),
    )
    for mode in (
        {
            "user_tokens": (bound,),
            "confirmation_key": SecretStr("member-confirmation-key-1234567890123456"),
        },
        {"password_only": True, "confirmation_key": SecretStr(PREVIOUS)},
    ):
        with pytest.raises(ValueError):
            validate_member_configuration(settings, slack, MemberRuntimeConfig(**common, **mode))


def test_http_rotation_keeps_original_message_identity_and_rechecks_each_report(
    settings, monkeypatch
):
    now = [datetime.now(UTC)]
    deadline = now[0] + timedelta(minutes=5)

    class Clock:
        @staticmethod
        def now(_):
            return now[0]

    monkeypatch.setattr(identity, "datetime", Clock)
    app = create_app(rotated(settings, expires_at=deadline))
    with TestClient(app) as client:
        assert beat(client, heartbeat(seq=1), CURRENT).status_code == 200
        assert beat(client, heartbeat(seq=2), PREVIOUS).status_code == 200
        original = resource_batch(seq=3)
        assert put(client, original, PREVIOUS).status_code == 200
        now[0] = deadline
        assert beat(client, heartbeat(seq=4), PREVIOUS).status_code == 401
        assert beat(client, heartbeat(seq=4), CURRENT).status_code == 200
        assert put(client, resource_batch(seq=5), PREVIOUS).status_code == 401
        assert put(client, resource_batch(seq=5), CURRENT).status_code == 200
        duplicate = put(client, original, CURRENT)
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"]
        assert PREVIOUS not in duplicate.text and CURRENT not in duplicate.text


def test_connected_live_preview_expires_old_token_on_frames_and_idle_control_renewal(
    settings, monkeypatch
):
    now = [datetime.now(UTC)]
    deadline = now[0] + timedelta(minutes=5)

    class Clock:
        @staticmethod
        def now(_):
            return now[0]

    monkeypatch.setattr(identity, "datetime", Clock)
    config = rotated(settings, expires_at=deadline)
    app = create_app(config)
    accepted = []
    original_accept = app.state.live_hub.accept

    def accept(connection, frame):
        accepted.append(frame)
        return original_accept(connection, frame)

    monkeypatch.setattr(app.state.live_hub, "accept", accept)
    with TestClient(app) as client:
        with client.websocket_connect(
            "/vega/live?agent_id=agent-a&node_id=node-a", headers={"X-Agent-Token": PREVIOUS}
        ) as ws:
            greeting = hello()
            ws.send_text(greeting.model_dump_json())
            assert ws.receive_json()["lease_seconds"] == 0
            now[0] = deadline
            ws.send_text(
                LiveFrame(
                    session_id=greeting.session_id, seq=1, resources=resource_observation()
                ).model_dump_json()
            )
            with pytest.raises(WebSocketDisconnect) as closed:
                # A lease queued just before the deadline may arrive before the close frame.
                for _ in range(4):
                    assert ws.receive_json()["type"] == "preview"
            assert closed.value.code == 1008
        assert accepted == []
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/vega/live?agent_id=agent-a&node_id=node-a", headers={"X-Agent-Token": PREVIOUS}
            ):
                pass
        with client.websocket_connect(
            "/vega/live?agent_id=agent-a&node_id=node-a", headers={"X-Agent-Token": CURRENT}
        ) as ws:
            ws.send_text(hello().model_dump_json())
            assert ws.receive_json()["lease_seconds"] == 0

    # Exercise the existing control loop with a ready queue instead of a real ten-second sleep.
    async def idle_expiry():
        now[0] = deadline - timedelta(seconds=1)
        hub = LiveHub()
        connection = hub.attach(hello())
        sent, closed = [], []

        class Socket:
            async def send_text(self, text):
                sent.append(text)
                now[0] = deadline

            async def close(self, *, code):
                closed.append(code)

        await send_controls(
            Socket(),
            hub,
            connection,
            authorize=lambda: require_agent(config, "agent-a", "node-a", PREVIOUS),
        )
        assert len(sent) == 1 and closed == [1008]
        assert PREVIOUS not in sent[0] and CURRENT not in sent[0]
        hub.detach(connection)

    asyncio.run(idle_expiry())
