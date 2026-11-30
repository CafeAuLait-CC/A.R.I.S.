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
    metrics = {row.label: row.value for row in content.fields}
    assert metrics == {
        "Recorded use": "111.979 GPU h",
        "Session occupancy": "112.074 GPU h",
        "Verified short gaps": "0.095 GPU h",
        "Node sampling coverage": "99.978%",
        "Unverified GPU time": "6m 44s",
        "Uncovered GPU time": "0s",
    }
    assert (
        content.summary == "ubco · 2026-11-23 — 2026-11-29" and "Unknown" not in content.fallback()
    )
    assert "2026-11-30 00:05" in content.context[-1] and "America/Vancouver" in content.context[-1]
    assert [block["type"] for block in notice_blocks(content)] == [
        "header",
        "section",
        "section",
        "context",
        "context",
        "context",
    ]
    assert len(notice_blocks(content)[2]["fields"]) == 6
    raw = summary.model_dump(mode="json")
    raw.pop("sampling_coverage")
    assert WeeklyDigestSummary.model_validate(raw).model_dump(mode="json") == raw
    no_breakdown = WeeklyDigestTemplate().render(raw)
    assert (
        "breakdown unavailable" in no_breakdown.fallback()
        and "Unverified GPU time" not in no_breakdown.fallback()
    )
    for known, missing, coverage, total, expected in (
        (1000, 0, "complete", summary.verified_usage_microseconds, "100.000%"),
        (10**15, 1, "partial", None, "99.999%"),
        (0, 1, "unknown", None, "0.000%"),
        (0, 0, "unknown", None, "Not available"),
    ):
        item = {
            **raw,
            "coverage": coverage,
            "total_usage_microseconds": total,
            "sampling_coverage": {
                "confirmed_gpu_microseconds": known,
                "unverified_gpu_microseconds": missing,
                "uncovered_gpu_microseconds": 0,
            },
        }
        body = WeeklyDigestTemplate().render(item)
        assert (
            next(row.value for row in body.fields if row.label == "Node sampling coverage")
            == expected
        )
        if missing == 1:
            assert (
                next(row.value for row in body.fields if row.label == "Unverified GPU time")
                == "<1s"
            )
    with pytest.raises(ValidationError):
        WeeklyDigestSummary.model_validate(
            {
                **summary.model_dump(),
                "coverage": "complete",
                "total_usage_microseconds": summary.verified_usage_microseconds,
            }
        )
