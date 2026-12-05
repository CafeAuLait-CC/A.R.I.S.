import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from aris.apps.agent import standalone
from aris.apps.agent.reporting import Reporter
from aris.apps.agent.spool import Spool
from aris.apps.agent.version import COLLECTOR_VERSION

TOKEN = "synthetic-collector-token-never-real"


def settings(tmp_path):
    return standalone.FileSettings(
        id="agent-demo",
        node_id="demo",
        token=TOKEN,
        api_url="https://aris.example.test",
        spool_path=tmp_path / "spool.sqlite3",
    )


def test_saved_identity_ignores_shell_and_cwd_and_has_private_permissions(tmp_path, monkeypatch):
    config = tmp_path / "config" / "config.json"
    original = settings(tmp_path)
    standalone.save_config(config, original)
    monkeypatch.setenv("ARIS_AGENT_ID", "wrong-agent")
    monkeypatch.setenv("ARIS_AGENT_API_URL", "https://wrong.example.test")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.agent").write_text("ARIS_AGENT_NODE_ID=wrong-node\n")
    restored = standalone.load_config(config)
    assert restored.id == original.id and restored.api_url == original.api_url
    assert restored.node_id == original.node_id and restored.token.get_secret_value() == TOKEN
    assert config.stat().st_mode & 0o777 == 0o600
    assert config.parent.stat().st_mode & 0o777 == 0o700
    assert "**********" not in config.read_text()
    with pytest.raises(FileExistsError):
        standalone.save_config(config, original)


def test_import_keeps_backlog_sequence_and_original_spool_bytes(tmp_path, monkeypatch):
    original = settings(tmp_path)
    spool = Spool(original.spool_path, original.id, original.node_id)
    first = spool.enqueue_heartbeat("host", "ok")
    before = original.spool_path.read_bytes()
    env = tmp_path / ".env.agent"
    env.write_text(
        f"ARIS_AGENT_ID=agent-demo\nARIS_AGENT_NODE_ID=demo\nARIS_AGENT_TOKEN={TOKEN}\nARIS_AGENT_API_URL=https://aris.example.test\nARIS_AGENT_SPOOL_PATH=spool.sqlite3\nARIS_AGENT_LIVE_ENABLED=true\n"
    )
    env.chmod(0o600)
    monkeypatch.setenv("ARIS_AGENT_ID", "wrong")
    imported = standalone.import_environment(env)
    standalone.save_config(tmp_path / "config/config.json", imported)
    assert imported.spool_path == original.spool_path and imported.live_enabled
    assert original.spool_path.read_bytes() == before
    reopened = Spool(imported.spool_path, imported.id, imported.node_id)
    assert reopened.pending() == [first]
    assert reopened.enqueue_heartbeat("host", "ok").seq == first.seq + 1
    assert first.agent_version == COLLECTOR_VERSION


def test_private_config_rejects_symlinks_public_mode_and_identity_changes(tmp_path):
    original = settings(tmp_path)
    config = tmp_path / "config/config.json"
    standalone.save_config(config, original)
    link = tmp_path / "link.json"
    link.symlink_to(config)
    with pytest.raises(OSError):
        standalone.load_config(link)
    config.chmod(0o644)
    with pytest.raises(PermissionError):
        standalone.load_config(config)
    config.chmod(0o600)
    previous = config.read_text()
    changed = original.model_copy(update={"node_id": "other"})
    with pytest.raises(ValueError, match="preserve identity"):
        standalone.save_config(config, changed, previous=previous)
    assert config.read_text() == previous
    rotated = original.model_copy(update={"api_url": "https://new.example.test"})
    standalone.save_config(config, rotated, previous=previous)
    assert standalone.load_config(config).api_url == rotated.api_url


def test_migration_rejects_missing_or_wrong_identity_spool(tmp_path):
    original = settings(tmp_path)
    with pytest.raises(ValueError, match="required"):
        standalone.validate_spool(original, require_existing=True)
    Spool(original.spool_path, "another-agent", "another-node")
    before = original.spool_path.read_bytes()
    with pytest.raises(ValueError, match="could not be verified"):
        standalone.validate_spool(original)
    assert original.spool_path.read_bytes() == before


def test_noninteractive_first_start_fails_without_leaking_config_token(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "private/config.json"
    monkeypatch.setattr("sys.argv", ["vega-collector", "--config", str(config)])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit) as result:
        standalone.main()
    assert result.value.code == 2
    assert not config.exists()
    config.parent.mkdir(mode=0o700)
    config.write_text(json.dumps({"format_version": 1, "settings": {"token": TOKEN}}))
    config.chmod(0o600)
    with pytest.raises(SystemExit):
        standalone.main()
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert "--configure" in captured.err


def test_user_and_system_paths_are_independent_of_executable_and_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert standalone.default_paths() == (
        tmp_path / "config/aris-vega/config.json",
        tmp_path / "state/aris-vega/spool.sqlite3",
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert standalone.default_paths() == (
        Path("/etc/aris-vega/config.json"),
        Path("/var/lib/aris-vega/spool.sqlite3"),
    )


def test_url_tokens_and_relative_state_do_not_pass_validation(tmp_path):
    data = settings(tmp_path).model_dump()
    for updates in (
        {"api_url": "http://external.example.test"},
        {"api_url": "https://example.test/?token=hidden"},
        {"spool_path": "relative.sqlite3"},
    ):
        with pytest.raises(ValidationError):
            standalone.FileSettings.model_validate({**data, **updates})


def test_normal_success_is_quiet_and_errors_are_throttled_then_recovered():
    records = []
    now = [0.0]
    reporter = Reporter(sink=records.append, clock=lambda: now[0])
    success = {"phase": "delivery", "error_type": None, "delivered": 2}
    reporter.emit(success)
    assert records == []
    failure = {"phase": "delivery", "error_type": "ConnectError", "http_status": None}
    reporter.emit(failure)
    for _ in range(50):
        reporter.emit(failure)
    assert len(records) == 1 and records[0]["level"] == "warning"
    now[0] = 301
    reporter.emit(failure)
    assert records[-1]["suppressed_repeats"] == 50
    reporter.emit(success)
    assert len(records) == 3 and records[-1]["phase"] == "delivery_recovered"
    reporter.emit(success)
    assert len(records) == 3


def test_debug_logs_packet_summaries_but_does_not_enable_credential_fields():
    records = []
    reporter = Reporter("debug", sink=records.append)
    reporter.emit({"phase": "sample", "seq": 2, "token": TOKEN, "payload": TOKEN})
    reporter.emit({"phase": "delivery", "error_type": "HTTPStatusError", "http_status": 401})
    assert records[0]["level"] == "debug" and records[1]["level"] == "error"
    assert TOKEN not in json.dumps(records)
