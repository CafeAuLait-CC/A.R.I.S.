"""Quiet service logs, bounded repeated errors, and explicit debug packet summaries."""

import json
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
FIELDS = {
    "phase",
    "error_type",
    "http_status",
    "retry_in_seconds",
    "buffer",
    "seq",
    "delivered",
    "acknowledged_sequences",
    "cache_error",
    "quality",
    "disk_queries_enabled",
    "version",
    "agent_id",
    "node_id",
    "state_path",
}


def _write(value: dict[str, object]) -> None:
    print(json.dumps(value), file=sys.stderr, flush=True)


class Reporter:
    def __init__(
        self,
        level: str = "info",
        *,
        sink: Callable[[dict[str, object]], None] = _write,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.level, self.sink, self.clock = LEVELS[level], sink, clock
        self.lock = threading.Lock()
        self.failures: dict[str, tuple[tuple[object, ...], float, int]] = {}

    def _emit(self, level: str, value: dict[str, object]) -> None:
        if LEVELS[level] >= self.level:
            self.sink({"time": datetime.now(UTC).isoformat(), "level": level, **value})

    def emit(self, value: dict[str, object]) -> None:
        with self.lock:
            phase = str(value.get("phase", "collector"))
            safe = {k: v for k, v in value.items() if k in FIELDS}
            failed = bool(value.get("error_type") or value.get("cache_error")) or value.get(
                "quality"
            ) in {"error", "partial", "unsupported"}
            previous = self.failures.get(phase)
            if failed:
                signature = tuple(
                    value.get(k) for k in ("error_type", "http_status", "cache_error", "quality")
                )
                now = self.clock()
                if (
                    self.level > LEVELS["debug"]
                    and previous
                    and previous[0] == signature
                    and now - previous[1] < 300
                ):
                    self.failures[phase] = (signature, previous[1], previous[2] + 1)
                    return
                self.failures[phase] = (signature, now, 0)
                safe.pop("acknowledged_sequences", None)
                if previous and previous[2]:
                    safe["suppressed_repeats"] = previous[2]
                level = (
                    "error"
                    if phase in {"sample", "delivery_stopped", "collector_failed", "collector_lock"}
                    or value.get("http_status") in {401, 403}
                    else "warning"
                )
                self._emit(level, safe)
            else:
                if previous:
                    self.failures.pop(phase)
                    self._emit(
                        "info", {"phase": phase + "_recovered", "suppressed_repeats": previous[2]}
                    )
                self._emit("info" if phase in {"started", "stopped"} else "debug", safe)


_reporter = Reporter()


def configure_reporting(level: str) -> None:
    global _reporter
    _reporter = Reporter(level)


def report(value: dict[str, object]) -> None:
    _reporter.emit(value)
