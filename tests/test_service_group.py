import signal
from threading import Event

import pytest

from aris.apps.ops.service_group import run_group


def test_group_waits_for_all_then_drains_on_signal():
    drained = []
    first = Event()
    previous = signal.getsignal(signal.SIGTERM)

    def record(ctx):
        ctx.ready.set()
        first.set()
        assert ctx.stop.wait(4)
        drained.append("recorded")

    def report(ctx):
        assert first.wait(2)
        ctx.ready.set()
        assert ctx.stop.wait(4)
        drained.append("reported")

    def ready():
        drained.append("ready")
        signal.raise_signal(signal.SIGTERM)

    run_group({"record": record, "report": report}, ready)
    assert drained[0] == "ready"
    assert set(drained[1:]) == {"recorded", "reported"}
    assert signal.getsignal(signal.SIGTERM) == previous


@pytest.mark.parametrize("kind", ["returned", "error", "exit", "timeout"])
def test_partial_worker_group_never_claims_ready(kind):
    closed = Event()
    announced = Event()
    started = Event()

    def peer(ctx):
        started.set()
        ctx.ready.set()
        assert ctx.stop.wait(4)
        closed.set()

    def bad(ctx):
        assert started.wait(2)
        if kind == "error":
            raise ValueError("secret")
        if kind == "exit":
            raise SystemExit(2)
        if kind == "timeout":
            assert ctx.stop.wait(4)

    with pytest.raises((RuntimeError, TimeoutError)) as error:
        run_group({"peer": peer, "bad": bad}, announced.set, startup_seconds=0.2)
    assert not announced.is_set() and closed.is_set()
    assert "secret" not in str(error.value)


def test_group_wiring_keeps_command_scopes_and_separates_schedules(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pydantic import SecretStr

    from aris.apps.ops import combined
    from aris.apps.ops.service_group import ServiceContext

    called = []
    ctx = ServiceContext(Event())

    def cli(args, **kwargs):
        assert kwargs["context"] is ctx
        called.append(args)
        if "control" in kwargs:
            assert kwargs["control"].origin == "http://127.0.0.1:53383"

    for module in (combined.member_ui, combined.identity_ui, combined.weekly_coverage):
        monkeypatch.setattr(module, "main", cli)
    monkeypatch.setattr(combined, "run_m2_worker", lambda *a, **k: called.append(a[-1]))
    monkeypatch.setattr(
        combined, "run_lyra_worker", lambda *a, **k: called.append(k["coverage_hints"])
    )
    settings = SimpleNamespace(read_token=SecretStr("fixture"))
    groups = [
        combined.interaction_loops(
            settings,
            None,
            None,
            portal=tmp_path,
            port=53387,
            control_origin="http://127.0.0.1:53383",
        ),
        combined.command_loops(
            settings,
            None,
            None,
            portal=tmp_path,
            identity=tmp_path,
            identity_slack=tmp_path,
            mapping=tmp_path,
        ),
        combined.accounting_loops(settings, None, weekly=tmp_path, coverage=tmp_path),
    ]
    for group in groups:
        for run in group.values():
            run(ctx)
    assert called[0][-2:] == ["--port", "53387"]
    assert called[1] == "home"
    assert called[2][-1] == called[3][-1] == "--worker"
    assert called[4:7] == ["commands", "events", True]
    assert called[-1][-1] == "--run"


def test_concurrent_worker_logs_keep_each_record_and_newline_in_one_write(monkeypatch):
    import json
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from io import StringIO

    from aris.apps.ops.service_group import write_record

    pieces = []

    class Output(StringIO):
        def write(self, text):
            pieces.append(text)
            return super().write(text)

    monkeypatch.setattr(sys, "stdout", Output())
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(write_record, [{"sequence": i} for i in range(100)]))
    assert len(pieces) == 100 and all(p.endswith("\n") for p in pieces)
    assert sorted(json.loads(p)["sequence"] for p in pieces) == list(range(100))
