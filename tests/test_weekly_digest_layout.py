from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from aris.interfaces.slack.notifications import notice_blocks
from aris.modules.nova.usage_digest_schemas import WeeklyDigestSelection, WeeklyDigestSummary
from aris.modules.nova.usage_digest_service import WeeklyDigestTemplate


def test_readable_weekly_metrics_preserve_partial_zero_missing_and_legacy_summary():
    summary = WeeklyDigestSummary(
        selection=WeeklyDigestSelection(
            source="daily_rollups",
            id=uuid4(),
            node_id="ubco",
            week=date(2026, 11, 23),
            timezone="America/Vancouver",
            mode="node",
            recipient_user_id=uuid4(),
        ),
        saved_at=datetime(2026, 11, 30, 7, 5, tzinfo=UTC),
        coverage="partial",
        verified_usage_microseconds=403124617876,
        total_usage_microseconds=None,
        verified_gap_microseconds=340770339,
        verified_session_microseconds=403465388215,
        sampling_coverage={
            "confirmed_gpu_microseconds": 1813996076219,
            "unverified_gpu_microseconds": 403923781,
            "uncovered_gpu_microseconds": 0,
        },
    )
    content = WeeklyDigestTemplate().render(summary.model_dump(mode="json"))
    assert content.summary == "Nov 23–29, 2026 · ubco · 112h 4m recorded"
    assert [block["type"] for block in notice_blocks(content)] == ["header", "section"]
    raw = summary.model_dump(mode="json")
    raw.pop("sampling_coverage")
    assert WeeklyDigestSummary.model_validate(raw).model_dump(mode="json") == raw
    assert WeeklyDigestTemplate().render(raw) == content
    other = {
        **raw,
        "selection": {**raw["selection"], "node_id": "ubcv", "id": str(uuid4())},
        "verified_usage_microseconds": 0,
        "verified_gap_microseconds": 0,
        "verified_session_microseconds": 0,
    }
    digest = WeeklyDigestTemplate().render({"reports": [raw, other]})
    assert digest.summary == "Nov 23–29, 2026 · 112h 4m recorded"
    assert [(f.label, f.value) for f in digest.fields] == [("ubco", "112h 4m"), ("ubcv", "0m")]
    assert not digest.context
    assert len(notice_blocks(digest)) == 3
    assert "coverage" not in digest.fallback().lower()
    unknown = {**other, "coverage": "unknown"}
    mixed = WeeklyDigestTemplate().render({"reports": [raw, unknown]})
    assert mixed.fields[1].value == "Unavailable"
    assert "Usage unavailable" in WeeklyDigestTemplate().render(unknown).summary
    for key, value in (
        ("node_id", "ubco"),
        ("timezone", "UTC"),
        ("week", "2026-11-30"),
        ("recipient_user_id", str(uuid4())),
        ("mode", "mine"),
        ("channel_id", "C1234"),
    ):
        with pytest.raises(ValidationError):
            WeeklyDigestTemplate().render(
                {"reports": [raw, {**other, "selection": {**other["selection"], key: value}}]}
            )
    # Add exact durations before rounding. A small positive use must not appear as zero.
    short = [
        {
            **item,
            "coverage": "complete",
            "total_usage_microseconds": 31_000_000,
            "verified_usage_microseconds": 31_000_000,
            "verified_session_microseconds": None,
            "verified_gap_microseconds": None,
        }
        for item in (raw, other)
    ]
    exact = WeeklyDigestTemplate().render({"reports": short})
    assert [field.value for field in exact.fields] == ["<1m", "<1m"]
    assert exact.summary.endswith(" · 1m")
    with pytest.raises(ValidationError):
        WeeklyDigestSummary.model_validate(
            {
                **summary.model_dump(),
                "coverage": "complete",
                "total_usage_microseconds": summary.verified_usage_microseconds,
            }
        )
