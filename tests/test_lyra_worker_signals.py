"""Owned subprocesses cover signals at the boundaries of the recording idle wait."""

import os
import signal
import subprocess
import sys
from threading import Event, Thread

import pytest

import aris.apps.worker.lyra as worker


@pytest.mark.skipif(os.name != "posix", reason="Owned POSIX signal delivery")
@pytest.mark.parametrize("boundary", ["before_wait", "enter_wait", "repeated", "held_lock"])
def test_stop_signal_neither_deadlocks_nor_loses_its_wakeup(boundary):
    code = """
import signal,sys,time
from threading import Event
import aris.apps.worker.lyra as worker
boundary=sys.argv[1]
previous=signal.getsignal(signal.SIGTERM)
with worker._stop_after_tick(False) as stopping:
 if boundary=='enter_wait':
  original=worker.select.select
  def interrupted(*args):
   signal.raise_signal(signal.SIGTERM)
   return original(*args)
  worker.select.select=interrupted
 elif boundary=='held_lock':
  with Event()._cond:
   signal.raise_signal(signal.SIGTERM)
 else:
  signal.raise_signal(signal.SIGTERM)
  if boundary=='repeated':
   for _ in range(100):signal.raise_signal(signal.SIGTERM)
 start=time.monotonic()
 stopping.wait(60)
 assert stopping.is_set() and time.monotonic()-start<1
 assert stopping.reader.fileno()>=0 and stopping.writer.fileno()>=0
assert signal.getsignal(signal.SIGTERM)==previous
assert stopping.reader.fileno()==stopping.writer.fileno()==-1
print('stopped',flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, boundary],
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
    assert result.stdout == "stopped\n" and not result.stderr


def test_once_and_background_use_no_signal_socket(monkeypatch):
    def unexpected():
        pytest.fail("Only the persistent main-thread worker needs a signal wakeup socket")

    monkeypatch.setattr(worker.socket, "socketpair", unexpected)
    previous = signal.getsignal(signal.SIGTERM)
    with worker._stop_after_tick(True) as stopping:
        assert isinstance(stopping, Event)
    result = []

    def background():
        with worker._stop_after_tick(False) as stopping:
            result.append(isinstance(stopping, Event))

    thread = Thread(target=background)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive() and result == [True]
    assert signal.getsignal(signal.SIGTERM) == previous


def test_scope_failure_closes_wakeup_and_restores_handler():
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(ValueError, match="synthetic"):
        with worker._stop_after_tick(False) as stopping:
            assert isinstance(stopping, worker._TickStop)
            raise ValueError("synthetic")
    assert isinstance(stopping, worker._TickStop)
    assert stopping.reader.fileno() == stopping.writer.fileno() == -1
    assert signal.getsignal(signal.SIGTERM) == previous
