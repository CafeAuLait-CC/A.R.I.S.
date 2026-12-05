"""Configuration checks do not construct applications, access databases or bind sockets."""

import json
import sys
from datetime import UTC, datetime, timedelta

import pytest
import uvicorn

from aris.apps.api import main as entrypoint
from aris.core.config import Settings
from aris.core.db import SCHEMA_REVISION
from aris.interfaces.slack.config import SlackSettings
from tests.test_m2_composition import config as m2_config
from tests.test_m2_composition import private_file

TOKEN = "fixture-api-preflight-node-token-1234567890"
OLD = "fixture-api-preflight-old-token-1234567890"
PRIVATE_URL = "postgresql+psycopg://operator:fixture-preflight-private@never.invalid/aris"


def isolated(monkeypatch, *, overlap=False, database_url=PRIVATE_URL):
    def forbidden(*args, **kwargs):
        pytest.fail("Configuration-only validation must not initialize I/O or an application")

    monkeypatch.setattr(entrypoint, "build_engine", forbidden)
    monkeypatch.setattr(entrypoint, "create_app", forbidden)
    monkeypatch.setattr(uvicorn, "run", forbidden)
    agent = {"node_id": "fixture-node-a", "token": TOKEN}
    if overlap:
        agent["previous_token"] = {
            "token": OLD,
            "expires_at": datetime.now(UTC) - timedelta(days=1),
        }
    selected = Settings(
        _env_file=None,
        environment="test",
        database_url=database_url,
        read_token="fixture-api-preflight-read-token-1234567890",
        agent_credentials={"fixture-agent-a": agent},
    )
    monkeypatch.setattr(entrypoint, "Settings", lambda: selected)
    slack = SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id="")
    monkeypatch.setattr(entrypoint, "SlackSettings", lambda: slack)


@pytest.mark.parametrize("mode", ("default", "m2", "rotation"))
def test_api_configuration_check_is_private_and_has_no_startup_or_database_side_effects(
    tmp_path, monkeypatch, capsys, mode
):
    isolated(monkeypatch, overlap=mode == "rotation")
    argv = ["aris-api", "--check-config"]
    if mode == "m2":
        argv += ["--m2-config", str(private_file(tmp_path, m2_config()))]
    monkeypatch.setattr(sys, "argv", argv)
    entrypoint.main()
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result == {
        "result": "valid",
        "scope": "configuration_only",
        "required_schema": SCHEMA_REVISION,
        "database_accessed": False,
        "listener_started": False,
        "agent_count": 1,
        "token_overlap_count": int(mode == "rotation"),
        "expired_token_overlap_count": int(mode == "rotation"),
        "m2_configured": mode == "m2",
    }
    assert not captured.err
    assert not any(
        value in captured.out
        for value in (TOKEN, OLD, PRIVATE_URL, "fixture-agent-a", "fixture-node-a", str(tmp_path))
    )


def test_api_configuration_failures_have_fixed_output_and_exit_without_initializing_services(
    tmp_path, monkeypatch, capsys
):
    for kind in (
        "settings",
        "database_url",
        "port",
        "missing",
        "malformed",
        "permissions",
        "credential_overlap",
    ):
        with monkeypatch.context() as context:
            database_url = (
                "not-a-sqlalchemy-url-" + TOKEN
                if kind == "database_url"
                else PRIVATE_URL.replace("@never.invalid", "@never.invalid:not-a-port")
                if kind == "port"
                else PRIVATE_URL
            )
            isolated(context, database_url=database_url)
            argv = ["aris-api", "--check-config"]
            if kind == "settings":

                def invalid():
                    raise ValueError(TOKEN + " " + PRIVATE_URL)

                context.setattr(entrypoint, "Settings", invalid)
            elif kind not in {"database_url", "port"}:
                path = tmp_path / (kind + ".json")
                if kind == "credential_overlap":
                    path = private_file(tmp_path, m2_config(confirmation_key=TOKEN))
                elif kind != "missing":
                    path.write_text(TOKEN + " " + PRIVATE_URL)
                    path.chmod(0o644 if kind == "permissions" else 0o600)
                argv += ["--m2-config", str(path)]
            context.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as stopped:
                entrypoint.main()
            assert stopped.value.code == 2
            captured = capsys.readouterr()
            assert json.loads(captured.out) == {
                "result": "invalid",
                "scope": "configuration_only",
                "code": "CONFIGURATION_INVALID",
                "database_accessed": False,
                "listener_started": False,
            }
            assert not captured.err
            assert not any(value in captured.out for value in (TOKEN, PRIVATE_URL, str(tmp_path)))
