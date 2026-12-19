import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from aris.apps.ops import worker_timings as timings

START = datetime(2026, 12, 14, 7, 5, tzinfo=UTC)
END = START + timedelta(hours=1)


def tick(ms, at=START, **values):
    return {"tick_started_at": at.isoformat(), "tick_elapsed_ms": ms, **values}


def write(path, *rows):
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    return path


def test_recording_counts_one_duration_per_tick_and_never_emits_raw_details(tmp_path):
    rows = [
        tick(
            i,
            START + timedelta(seconds=i),
            mode="lyra-recording-stable",
            job={"state": "completed", "id": "private"},
            source={"state": "private", "consumer_id": "private"},
            failures=[] if i < 20 else ["private"],
        )
        for i in range(1, 21)
    ]
    rows.append(tick(0, mode="lyra-recording", error_type="private"))
    path = write(tmp_path / "recording", *reversed(rows))
    report = timings.summarize(path, "recording", since=START, until=END)
    assert report["observed"] == {
        "ticks": 21,
        "p50_ms": 10,
        "p95_ms": 19,
        "max_ms": 20,
        "sum_ms": 210,
    }
    assert report["by_tick"]["with_job"]["ticks"] == 19
    assert report["by_tick"]["exception"]["ticks"] == 1
    assert report["by_tick"]["with_failures"]["ticks"] == 1
    assert report["recording_stage_counts"] == {"source.other": 20, "job.completed": 20}
    assert report["recording_completions"]["unidentified_ticks"] == 20
    assert report["recording_completions"]["repeated_known_id_ticks"] is None
    assert report["first_start"] == START.isoformat()
    assert report["last_start"] == (START + timedelta(seconds=20)).isoformat()
    assert "private" not in json.dumps(report)


def test_completed_jobs_group_whole_ticks_and_count_only_known_repetitions(tmp_path):
    first, second = str(uuid4()), str(uuid4())

    def row(ms, job_id, source, *, state="completed", failures=(), at=START):
        return tick(
            ms,
            at,
            mode="lyra-recording-stable",
            failures=failures,
            source={"state": source} if source else None,
            job={"id": job_id, "state": state},
            stage_elapsed_ms={"execute": 1},
        )

    path = write(
        tmp_path / "recording",
        row(15, first, "buffering"),
        row(20, first.upper(), "prepared", failures=["private"]),
        row(25, second, "prepared"),
        row(30, first, "buffering"),
        row(33, {}, None),
        row(37, None, "private"),
        row(40, first, "prepared", state="retry"),
        row(45, first, "prepared", at=END),
    )
    report = timings.summarize(path, "recording", since=START, until=END)
    result = report["recording_completions"]
    assert result["completed_ticks"] == 6
    assert result["distinct_known_ids"] == 2
    assert result["repeated_known_id_ticks"] == 2
    assert result["unidentified_ticks"] == 2
    costs = result["tick_ms_by_source"]
    assert costs["source.prepared"]["p95_ms"] == 25
    assert costs["source.buffering"]["sum_ms"] == 45
    assert costs["source.unreported"]["ticks"] == costs["source.other"]["ticks"] == 1
    assert report["by_tick"]["with_failures"]["ticks"] == 1
    assert all(word not in json.dumps(report).lower() for word in (first, second, "private"))


def test_reports_distinguish_due_delay_wait_work_and_week_assembly(tmp_path):
    plan, other = uuid4(), uuid4()
    local = START.astimezone(timings.UTC).isoformat()
    saved = {
        "state": "day_saved",
        "schedule_id": str(plan),
        "due_at": local,
        "build": {"private": True},
    }
    wait = {"state": "waiting_ledger", "schedule_id": str(plan)}
    rows = [
        tick(100, state="tick_processed", plans=[wait]),
        tick(1800, START + timedelta(minutes=5), state="tick_processed", plans=[saved]),
        tick(
            701,
            START + timedelta(minutes=6),
            state="tick_processed",
            plans=[{"state": "daily_report_saved", "schedule_id": str(plan)}],
        ),
        tick(1801, state="tick_processed", plans=[dict(saved, schedule_id=str(other))]),
        tick(1000, state="tick_processed", plans=[saved, wait]),
        tick(800, END, state="tick_processed", plans=[saved]),
        tick(1, START - timedelta(microseconds=1), state="tick_processed", plans=[wait]),
    ]
    path = write(tmp_path / "reports", *rows)
    all_plans = timings.summarize(path, "reports", since=START, until=END)
    assert all_plans["recording_completions"] is None
    assert all_plans["by_tick"]["unattributed"]["ticks"] == 1
    assert all_plans["by_tick"]["day_saved"]["ticks"] == 2
    report = timings.summarize(path, "reports", since=START, until=END, schedule=plan)
    assert report["observed_ticks"] == 3
    assert report["day_saves"] == [
        {
            "due_at": START.isoformat(),
            "save_tick_started_at": (START + timedelta(minutes=5)).isoformat(),
            "start_delay_ms": 300000,
            "save_tick_ms": 1800,
        }
    ]
    assert report["by_tick"]["daily_report_saved"]["max_ms"] == 701
    assert report["by_tick"]["waiting_ledger"]["sum_ms"] == 100
    assert report["input_counts"] == {"lines": 7, "not_selected": 2, "outside_range": 2}
    assert all(value not in json.dumps(report) for value in (str(plan), str(other), "private"))


def test_tail_limit_and_partial_untrusted_records_are_explicit(tmp_path, monkeypatch):
    path = write(
        tmp_path / "report",
        {"ignore": "x" * 300},
        tick(9, state="tick_processed", plans=[{"state": "hidden"}]),
        tick(8, state="tick_processed", plans=[{"state": "day_saved", "due_at": "hidden"}]),
    )
    with path.open("ab") as out:
        out.write(b'{"hidden":')
    monkeypatch.setattr(timings, "MAX_BYTES", path.stat().st_size - 12)
    report = timings.summarize(path, "reports", since=START, until=END)
    assert report["tail_limited"] and report["input_counts"] == {
        "leading_partial": 1,
        "trailing_partial": 1,
        "invalid_day_due": 1,
        "lines": 3,
    }
    assert report["day_saves"] == []
    assert report["by_tick"]["other"]["ticks"] == 1
    assert "hidden" not in json.dumps(report)


def test_no_timing_does_not_mean_zero_duration(tmp_path):
    path = write(
        tmp_path / "bad",
        {"state": "tick_processed"},
        {"state": "unrelated"},
        tick(False, state="tick_processed"),
        tick(-1, state="tick_processed"),
        tick(4, START.replace(tzinfo=None), state="tick_processed"),
        False,
    )
    with path.open("ab") as out:
        out.write(b'{"state":1,"state":"tick_processed"}\n\xff\n')
    report = timings.summarize(path, "reports", since=START, until=END)
    assert report["observed"] is report["first_start"] is None
    assert report["observed_ticks"] == 0
    assert report["input_counts"] == {"lines": 8, "untimed": 1, "other_records": 1, "invalid": 6}


def test_cli_limits_and_timezone_offsets(tmp_path, monkeypatch, capsys):
    path = write(tmp_path / "test", tick(12, mode="lyra-recording", failures=[]))
    args = [
        "recording",
        str(path),
        "--since",
        "2026-12-14T00:05:00-07:00",
        "--until",
        END.isoformat(),
    ]
    assert timings.main(args) == 0
    assert json.loads(capsys.readouterr().out)["observed_ticks"] == 1
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(SystemExit):
        timings.main([args[0], str(link), *args[2:]])
    with pytest.raises(SystemExit):
        timings.main([*args, "--schedule", str(uuid4())])
    for start in (START.replace(tzinfo=None), END):
        with pytest.raises(ValueError):
            timings.summarize(path, "reports", since=start, until=END)
    with monkeypatch.context() as patch:
        patch.setattr(timings, "MAX_LINES", 0)
        with pytest.raises(ValueError, match="Too many"):
            timings.summarize(path, "reports", since=START, until=END)
    monkeypatch.setattr(timings, "MAX_LINE", 10)
    with pytest.raises(ValueError, match="Oversized"):
        timings.summarize(path, "reports", since=START, until=END)


def test_stage_costs_never_cover_other_work_or_include_untrusted_keys(tmp_path):
    row = tick(
        220,
        mode="lyra-recording-stable",
        failures=[],
        source={"state": "prepared"},
        dispatch={"state": "enqueued"},
        job={"id": "hidden", "state": "completed"},
    )
    results = [
        {"source": 12, "dispatch": 150, "execute": 55, "claim": 1},
        {"source": 220, "execute": 10},
        {"private": 1},
        {"execute": True},
        {"claim": -2},
        "secret",
    ]
    path = write(tmp_path / "log", row, *(dict(row, stage_elapsed_ms=x) for x in results))
    report = timings.summarize(path, "recording", since=START, until=END)
    assert report["observed_ticks"] == 7
    assert report["input_counts"] == {
        "lines": 7,
        "without_stage_times": 1,
        "invalid_stage_times": 5,
    }
    assert {k: v["sum_ms"] for k, v in report["recording_stage_times"].items()} == {
        "source.prepared": 12,
        "dispatch.enqueued": 150,
        "execute.with_job": 55,
        "claim.with_job": 1,
    }
    assert all(word not in json.dumps(report) for word in ("private", "hidden", "secret"))
