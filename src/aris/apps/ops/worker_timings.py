"""Bounded, local timing summaries for existing Lyra periodic worker logs."""

import argparse
import json
import os
import stat
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

Kind = Literal["recording", "reports"]
MAX_BYTES = 64 * 1024 * 1024
MAX_LINE = 1024 * 1024
MAX_LINES = 100_000
REPORT_PHASES = frozenset(
    {
        "waiting",
        "waiting_source",
        "waiting_ledger",
        "source_built",
        "day_saved",
        "daily_report_saved",
        "failed",
        "future_day",
        "snapshot_saved",
        "admitted",
        "caught_up",
        "prefix_prepared",
        "pending",
    }
)
RECORDING_STATES = {
    "source": {"buffering", "prepared", "caught_up", "missing", "blocked"},
    "dispatch": {"idle", "enqueued", "retry", "failed", "blocked", "completed"},
    "job": {"completed", "retry", "failed", "blocked"},
    "ledger_index": {"within_tail", "advanced", "caught_up", "blocked"},
}


def _instant(raw: object) -> datetime:
    if isinstance(raw, str) and 10 <= len(raw) <= 40:
        value = datetime.fromisoformat(raw)
        if value.tzinfo is not None:
            return value.astimezone(UTC)
    raise ValueError("Expected a timestamp including UTC offset")


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(items)
    if len(value) != len(items):
        raise ValueError("Duplicate field")
    return value


def _distribution(values: list[int]) -> dict[str, int]:
    # Nearest rank, including single observations. Never invent an empty median.
    ordered = sorted(values)
    return {
        "ticks": len(ordered),
        "p50_ms": ordered[(len(ordered) - 1) // 2],
        "p95_ms": ordered[(95 * len(ordered) - 1) // 100],
        "max_ms": ordered[-1],
        "sum_ms": sum(ordered),
    }


def _stage_label(item: dict[str, Any], key: str) -> str | None:
    stage = item.get(key)
    if not isinstance(stage, dict):
        return None
    status = stage.get("state")
    label = status if isinstance(status, str) and status in RECORDING_STATES[key] else "other"
    return f"{key}.{label}"


class _CompletedJobs:
    """Count observed completions, not ledger postings or distinct users."""

    def __init__(self) -> None:
        self.seen: set[UUID] = set()
        self.unidentified = 0
        self.repeats = 0
        self.by_source: dict[str, list[int]] = defaultdict(list)

    def observe(self, item: dict[str, Any], ms: int) -> None:
        job = item.get("job")
        if not isinstance(job, dict) or job.get("state") != "completed":
            return
        # A later stage can fail after completion. Retain that evidence even
        # though the whole tick remains in the separate with_failures group.
        source = _stage_label(item, "source") or "source.unreported"
        self.by_source[source].append(ms)
        raw = job.get("id")
        try:
            if not isinstance(raw, str) or len(raw) != 36:
                raise ValueError
            key = UUID(raw)
            if str(key) != raw.lower():
                raise ValueError
        except ValueError:
            self.unidentified += 1
            return
        if key in self.seen:
            self.repeats += 1
        self.seen.add(key)

    def summary(self) -> dict[str, Any]:
        known = len(self.seen) + self.repeats
        return {
            "completed_ticks": known + self.unidentified,
            "unidentified_ticks": self.unidentified,
            "distinct_known_ids": len(self.seen),
            "repeated_known_id_ticks": self.repeats if known else None,
            "tick_ms_by_source": {k: _distribution(v) for k, v in self.by_source.items()},
        }


def _classify(item: dict[str, Any], kind: Kind, counters: Counter[str]) -> str:
    if kind == "reports":
        plans = item.get("plans")
        if not isinstance(plans, list) or len(plans) != 1 or not isinstance(plans[0], dict):
            # One clock covers the entire tick. Do not attribute it to each plan.
            return "unattributed"
        state = plans[0].get("state")
        return state if isinstance(state, str) and state in REPORT_PHASES else "other"
    if "error_type" in item:
        return "exception"
    if not isinstance(item.get("failures"), list):
        return "unattributed"
    for key in RECORDING_STATES:
        if (label := _stage_label(item, key)) is not None:
            counters[label] += 1
    if item["failures"]:
        return "with_failures"
    if item.get("job") is not None:
        return "with_job"
    return "without_job"


def summarize(
    path: Path, kind: Kind, *, since: datetime, until: datetime, schedule: UUID | None = None
) -> dict[str, Any]:
    """Summarize complete records in a bounded file tail, selected by tick start."""
    if kind not in ("reports", "recording") or since.tzinfo is None or until.tzinfo is None:
        raise ValueError("Expected a log type and time zone aware range")
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    if until <= since:
        raise ValueError("Invalid time range")
    if schedule is not None and kind != "reports":
        raise ValueError("A schedule filter requires a periodic report log")
    counts: Counter[str] = Counter()
    stages: Counter[str] = Counter()
    completed = _CompletedJobs()
    stage_times: dict[str, list[int]] = defaultdict(list)
    phases: dict[str, list[int]] = defaultdict(list)
    starts: list[datetime] = []
    elapsed: list[int] = []
    days: list[dict[str, Any]] = []
    # Refuse devices, pipes and symlinks. Limit by the original EOF even under append.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Expected a regular worker log")
        size = metadata.st_size
        offset = max(0, size - MAX_BYTES)
        if offset:
            stream.seek(offset - 1)
            if stream.read(1) != b"\n":
                stream.readline(min(MAX_LINE + 1, size - offset))
                if stream.tell() - offset > MAX_LINE:
                    raise ValueError("Oversized log line")
                counts["leading_partial"] += 1
        while stream.tell() < size:
            counts["lines"] += 1
            if counts["lines"] > MAX_LINES:
                raise ValueError("Too many log records")
            raw = stream.readline(min(MAX_LINE + 1, size - stream.tell()))
            if len(raw) > MAX_LINE:
                raise ValueError("Oversized log line")
            if not raw:
                raise ValueError("Log changed while reading")
            if not raw.endswith(b"\n"):
                counts["trailing_partial"] += 1
                break
            try:
                item = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
                if not isinstance(item, dict):
                    raise ValueError("Invalid worker record")
                matches = (
                    item.get("mode") in ("lyra-recording-stable", "lyra-recording")
                    if kind == "recording"
                    else item.get("state") == "tick_processed"
                )
                if not matches:
                    counts["other_records"] += 1
                    continue
                if "tick_started_at" not in item and "tick_elapsed_ms" not in item:
                    counts["untimed"] += 1
                    continue
                started = _instant(item.get("tick_started_at"))
                ms = item.get("tick_elapsed_ms")
                if type(ms) is not int or not 0 <= ms <= 2**63 - 1:
                    raise ValueError("Invalid elapsed time")
            except (ValueError, OverflowError, RecursionError):
                counts["invalid"] += 1
                continue
            if not since <= started < until:
                counts["outside_range"] += 1
                continue
            if schedule is not None:
                plans = item.get("plans")
                if (
                    not isinstance(plans, list)
                    or len(plans) != 1
                    or not isinstance(plans[0], dict)
                    or plans[0].get("schedule_id") != str(schedule)
                ):
                    counts["not_selected"] += 1
                    continue
            phase = _classify(item, kind, stages)
            phases[phase].append(ms)
            starts.append(started)
            elapsed.append(ms)
            if kind == "recording":
                completed.observe(item, ms)
                timings = item.get("stage_elapsed_ms")
                if timings is None:
                    counts["without_stage_times"] += 1
                elif (
                    not isinstance(timings, dict)
                    or not timings
                    or set(timings) - {"source", "dispatch", "claim", "execute", "ledger_index"}
                    or any(type(value) is not int or value < 0 for value in timings.values())
                    or sum(timings.values()) > ms
                ):
                    counts["invalid_stage_times"] += 1
                else:
                    for key, value in timings.items():
                        if key in ("claim", "execute"):
                            label = f"{key}.{phase}"
                        else:
                            label = _stage_label(item, key) or f"{key}.unreported"
                        stage_times[label].append(value)
            if phase == "day_saved":
                try:
                    due = _instant(item["plans"][0].get("due_at"))
                    start_delay = round((started - due).total_seconds() * 1000)
                    if start_delay < 0:
                        raise ValueError("Start preceded due time")
                except (ValueError, OverflowError):
                    counts["invalid_day_due"] += 1
                    continue
                days.append(
                    {
                        "due_at": due.isoformat(),
                        "save_tick_started_at": started.isoformat(),
                        "start_delay_ms": start_delay,
                        "save_tick_ms": ms,
                    }
                )
        if os.fstat(stream.fileno()).st_size < size:
            raise ValueError("Log truncated during measurement")
    starts.sort()
    return {
        "kind": kind,
        "schedule_filtered": schedule is not None,
        "since": since.isoformat(),
        "until_exclusive": until.isoformat(),
        "tail_limited": bool(offset),
        "scanned_bytes": size - offset,
        "input_counts": dict(counts),
        "observed_ticks": len(starts),
        "first_start": starts[0].isoformat() if starts else None,
        "last_start": starts[-1].isoformat() if starts else None,
        "observed": _distribution(elapsed) if elapsed else None,
        "by_tick": {name: _distribution(values) for name, values in phases.items()},
        "recording_stage_counts": dict(stages),
        "recording_stage_times": {key: _distribution(v) for key, v in stage_times.items()},
        "recording_completions": completed.summary() if kind == "recording" else None,
        "day_saves": days,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("reports", "recording"))
    parser.add_argument("log", type=Path)
    parser.add_argument("--since", required=True, help="Inclusive ISO time with UTC offset")
    parser.add_argument("--until", help="Exclusive ISO time with UTC offset (default now)")
    parser.add_argument(
        "--schedule", type=UUID, help="Restrict reports to one schedule's own ticks"
    )
    args = parser.parse_args(argv)
    try:
        report = summarize(
            args.log,
            args.kind,
            since=_instant(args.since),
            schedule=args.schedule,
            until=_instant(args.until) if args.until is not None else datetime.now(UTC),
        )
    except (OSError, ValueError, OverflowError):
        parser.error("Check the time range and provide a readable bounded regular worker log")
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
