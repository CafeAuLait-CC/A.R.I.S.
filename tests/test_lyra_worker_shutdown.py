"""SIGTERM must finish an owned recording transaction and interrupt only the idle wait."""

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from aris.apps.composition.lyra import build_lyra_components
from aris.modules.lyra.models import UsageRecordingJobRow
from tests.test_lyra_composition import private_file
from tests.test_recording_pump import recorded
from tests.test_stable_pipeline import (
    admin_state,
    derivations,
    history_state,
    incoming,
    ledger,
    partition_recording,
)
from tests.test_stable_recording_worker import stable_config
from tests.test_usage_ledger import POST

__all__ = ["admin_state", "derivations", "history_state", "ledger", "partition_recording"]

CHILD = """
import signal,sys,time
from datetime import datetime
from pathlib import Path
import aris.apps.worker.lyra as worker
from aris.apps.composition.lyra import load_lyra_config
from aris.core.config import Settings
config,marker,release,mode,frozen=map(str,sys.argv[1:])
original=worker.build_lyra_components
def build(*args,**kwargs):
 kwargs['clock']=lambda:datetime.fromisoformat(frozen)
 graph=original(*args,**kwargs)
 if mode=='transaction':
  recorder=graph.pump.jobs.stable_recorder
  record=recorder.record_in_transaction
  def blocking(*args,**kwargs):
   value=record(*args,**kwargs)
   Path(marker).write_text('recording transaction remains open')
   deadline=time.monotonic()+10
   while not Path(release).exists():
    if time.monotonic()>deadline:raise RuntimeError('Synthetic release timed out')
    time.sleep(.01)
   return value
  recorder.record_in_transaction=blocking
 return graph
worker.build_lyra_components=build
previous=signal.getsignal(signal.SIGTERM)
worker.run_lyra_worker(load_lyra_config(Path(config)),settings=Settings(_env_file=None))
assert signal.getsignal(signal.SIGTERM)==previous,'Prior signal handler was not restored'
"""


@contextmanager
def persistent_process(tmp_path, state, config, mode):
    marker, release = tmp_path / "inside-transaction", tmp_path / "release-transaction"
    source = tmp_path / "controlled_worker.py"
    source.write_text(CHILD)
    env = {key: value for key, value in os.environ.items() if not key.startswith(("ARIS_", "PG"))}
    env.update(
        ARIS_ENVIRONMENT="test",
        ARIS_DATABASE_URL=state[0].sessions.kw["bind"].url.render_as_string(hide_password=False),
    )
    child = subprocess.Popen(
        [
            sys.executable,
            str(source),
            str(private_file(tmp_path, config)),
            str(marker),
            str(release),
            mode,
            state[4]["now"].isoformat(),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield child, marker, release
    finally:
        release.touch()
        if child.poll() is None:
            child.terminate()
            try:
                child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()  # Only this isolated test-owned child; never a deployed worker.
                child.communicate(timeout=5)


def ready_graph(state):
    if state[0].sessions.kw["bind"].dialect.name != "postgresql" or os.name != "posix":
        pytest.skip("Owned POSIX signal and a real PostgreSQL recording transaction")
    config = stable_config(state).model_copy(update={"source_limit": 128, "poll_seconds": 60})
    graph = build_lyra_components(state[0].sessions, config, clock=lambda: state[4]["now"])
    producer = graph.pump.pipelines[0]
    producer.consume(POST, incoming(producer, limit=128))
    return config, graph


def test_sigterm_commits_the_inflight_recording_and_does_not_start_another_tick(
    partition_recording, tmp_path
):
    state = partition_recording
    config, _ = ready_graph(state)
    assert recorded(state[0]) == (0, 0)
    with persistent_process(tmp_path, state, config, "transaction") as (child, marker, release):
        deadline = time.monotonic() + 10
        while not marker.exists():
            assert child.poll() is None, child.communicate(timeout=1)
            if time.monotonic() >= deadline:
                child.send_signal(signal.SIGTERM)
                output, errors = child.communicate(timeout=5)
                pytest.fail("The recording never entered its transaction: " + output + errors)
            time.sleep(0.01)
        child.send_signal(signal.SIGTERM)
        time.sleep(0.05)
        assert child.poll() is None, "SIGTERM interrupted a recording before its commit"
        release.touch()
        output, errors = child.communicate(timeout=10)
        assert child.returncode == 0, output + errors
    reports = [json.loads(line) for line in output.splitlines()]
    assert len(reports) == 1 and reports[0]["job"]["state"] == "completed"
    assert recorded(state[0]) == (1, 45_000_000)
    with state[0].sessions() as db:
        job = db.get(UsageRecordingJobRow, reports[0]["claimed_job_id"])
        assert job.state == "completed" and job.attempts == 1


def test_sigterm_wakes_the_idle_wait_without_another_query_tick(partition_recording, tmp_path):
    state = partition_recording
    config, graph = ready_graph(state)
    for _ in range(6):
        value = graph.run_once()
        if value["dispatch"]["state"] == "idle" and value["job"] is None:
            break
    else:
        pytest.fail("Synthetic recording queue did not settle")
    before = recorded(state[0])
    with persistent_process(tmp_path, state, config, "idle") as (child, _, _release):
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=10), "The worker did not finish its first idle tick"
            first = child.stdout.readline()
        assert json.loads(first)["claimed_job_id"] is None
        started = time.monotonic()
        child.send_signal(signal.SIGTERM)
        output, errors = child.communicate(timeout=3)
        assert child.returncode == 0, first + output + errors
        assert time.monotonic() - started < 3 and not output.strip()
    assert recorded(state[0]) == before
