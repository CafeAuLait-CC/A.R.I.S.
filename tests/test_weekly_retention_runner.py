from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from aris.apps.ops.weekly_retention import WeeklyRetentionRunner
from aris.core.contracts import DomainError


def test_retention_runner_sleeps_without_a_deadline_and_wakes_for_real_retry():
    now = [datetime(2026, 11, 25, tzinfo=UTC)]
    stop = [False]
    runner = WeeklyRetentionRunner(
        SimpleNamespace(
            work=None,
            schedules=SimpleNamespace(clock=lambda: now[0]),
            prepared_logs=SimpleNamespace(retry_notified=lambda: None),
        )
    )
    calls, waits, emitted = [], [], []
    states = iter(("idle", "outage", "recovered"))

    def drain(stopping):
        state = next(states)
        calls.append(state)
        if state == "outage":
            raise DomainError("RETRYABLE_DATABASE_ERROR", "fixture database unavailable", 503)
        return {"state": "weekly_retention_processed", "needs_attention": False}, None

    class Wake:
        def clear(self):
            pass

        def wait(self, timeout):
            waits.append(timeout)
            if timeout is not None:
                now[0] += timedelta(seconds=timeout)
            elif len(waits) == 3:
                stop[0] = True
            # The first indefinite wait models a new report event, not a timer.

    runner.drain = drain
    runner.wakeup = Wake()
    runner.run(lambda: stop[0], emitted.append)
    assert calls == ["idle", "outage", "recovered"]
    assert waits == [None, 60, None]
    assert [item["state"] for item in emitted] == [
        "weekly_retention_processed",
        "weekly_retention_retry",
        "weekly_retention_processed",
    ]


def test_retention_runner_waits_until_the_persisted_job_deadline():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    stop, waits = [False], []
    runner = WeeklyRetentionRunner(
        SimpleNamespace(
            work=None,
            schedules=SimpleNamespace(clock=lambda: now),
            prepared_logs=SimpleNamespace(retry_notified=lambda: None),
        )
    )
    runner.drain = lambda _: ({"state": "waiting"}, now + timedelta(days=5))

    class Wake:
        def clear(self):
            pass

        def wait(self, timeout):
            waits.append(timeout)
            stop[0] = True

    runner.wakeup = Wake()
    runner.run(lambda: stop[0], lambda _: None)
    assert waits == [5 * 24 * 3600]
    for invalid in (0, 65, True):
        with pytest.raises(ValueError):
            WeeklyRetentionRunner(runner.workflow, max_steps=invalid)


def test_retention_listener_failure_wakes_an_indefinitely_waiting_runner():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    runner = WeeklyRetentionRunner(
        SimpleNamespace(
            work=None,
            schedules=SimpleNamespace(clock=lambda: now),
            prepared_logs=SimpleNamespace(retry_notified=lambda: None),
        )
    )
    runner.drain = lambda _: ({"state": "idle"}, None)

    class BrokenListener:
        def run(self, stopping, emit):
            raise RuntimeError("Fixture listener failed")

    runner.listener = BrokenListener()
    with pytest.raises(RuntimeError, match="Fixture listener failed"):
        runner.run(lambda: False, lambda _: None)


def test_each_new_closed_failure_is_emitted_once_without_repeating_idle_status():
    now = datetime(2026, 12, 5, tzinfo=UTC)
    stop, emitted = [False], []
    runner = WeeklyRetentionRunner(
        SimpleNamespace(
            work=None,
            schedules=SimpleNamespace(clock=lambda: now),
            prepared_logs=SimpleNamespace(retry_notified=lambda: None),
        )
    )
    attempts = iter((None, "first", None, "second"))
    waits = []

    def drain(stopping):
        attempt = next(attempts)
        value = {"state": "weekly_retention_processed", "needs_attention": True}
        if attempt is not None:
            value["closed_ledger_diagnostics"] = [{"stage": attempt, "sqlstate": "57014"}]
        return value, None

    class Wake:
        def clear(self):
            pass

        def wait(self, timeout):
            waits.append(timeout)
            stop[0] = len(waits) == 4

    runner.drain, runner.wakeup = drain, Wake()
    runner.run(lambda: stop[0], emitted.append)
    assert len(emitted) == 3
    assert [v["closed_ledger_diagnostics"][0]["stage"] for v in emitted[1:]] == [
        "first",
        "second",
    ]
    assert waits == [None] * 4
