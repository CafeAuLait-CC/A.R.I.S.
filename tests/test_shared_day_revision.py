from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from aris.modules.lyra.coverage_rollup import CoverageBucket, CoverageDuration, SavedCoverageRollup
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.daily_aggregate_schemas import aggregate_daily_rollup
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, UsagePostingConfiguration
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.shared_day_evidence import (
    SharedDayEvidence,
    SharedDayEvidenceRequest,
    SharedDayInterval,
)
from aris.modules.lyra.shared_day_revision import SharedDayRevision, revise_shared_day
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay
from aris.modules.lyra.window_schemas import (
    SampledUsageWindow,
    UsageWindowQuery,
    WindowCoverageCell,
    usage_window_fingerprint,
)
from aris.modules.lyra.window_snapshot_schemas import (
    CaptureUsageWindow,
    StoredUsageWindow,
    window_snapshot_fingerprint,
)
from aris.modules.vega.usage_archive_schemas import (
    UsageArchiveHead,
    UsageArchiveHeadQuery,
    archive_head_fingerprint,
)
from tests.test_trace_consumer import configuration

A, B, C = (UUID(int=i) for i in range(1, 4))
START = datetime(2026, 12, 4, tzinfo=UTC)
END = START + timedelta(days=1)


def cell(gpu, start, end, state, owner=None, reason="MULTIPLE_OWNERS"):
    return WindowCoverageCell(
        gpu_uuid=gpu,
        start_at=START + timedelta(seconds=start),
        end_at=START + timedelta(seconds=end),
        state=state,
        reason=reason,
        owner_id=owner,
    )


def snapshot(*, revised=False, claimed=False):
    trace = configuration()
    cfg = ProcessingCoverageConfiguration(
        trace=trace,
        recording=UsagePostingConfiguration(
            source_ref="fixture",
            recording_start_at=START,
            timing_fingerprint=residency_fingerprint(trace.continuity, trace.formation),
        ),
        gpu_uuids=("GPU-A", "GPU-B"),
    )
    q = UsageWindowQuery(node_id="node-a", start_at=START, end_at=END)
    src = UsageArchiveHead.model_construct(
        query=UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a"),
        highest_committed_seq=18,
        read_at=END,
    )
    src = src.model_copy(update={"fingerprint": archive_head_fingerprint(src)})
    head = UsageLedgerHead(node_id="node-a", revision=1, fingerprint="d" * 64)
    unknown_a = (
        (cell("GPU-A", 0, 10, "unknown"), cell("GPU-A", 10, 20, "unknown"))
        if revised
        else (cell("GPU-A", 0, 20, "unknown"),)
    )
    if claimed:
        unknown_a = (cell("GPU-A", 0, 20, "recorded", C, "COMMITTED_RECORDING"),)
    rest = (
        (
            cell("GPU-A", 20, 30, "recorded", C, "COMMITTED_RECORDING"),
            cell("GPU-A", 30, 86400, "observed_idle", reason="IDLE"),
        )
        if revised
        else (cell("GPU-A", 20, 86400, "observed_idle", reason="IDLE"),)
    )
    cells = (
        *unknown_a,
        *rest,
        cell("GPU-B", 0, 20, "unknown"),
        cell("GPU-B", 20, 86400, "observed_idle", reason="IDLE"),
    )
    unknown = sum(c.microseconds for c in cells if c.state == "unknown")
    recorded = sum(c.microseconds for c in cells if c.state == "recorded")
    win = SampledUsageWindow.model_construct(
        query=q,
        configuration=cfg,
        source=src,
        ledger=head,
        identity_revision=7,
        manifests=(),
        source_prefix_complete=True,
        coverage="partial",
        quota_usage_available=False,
        recorded_microseconds=recorded,
        verified_usage_microseconds=recorded,
        covered_gpu_microseconds=2 * 86400 * 1000000 - unknown,
        unknown_gpu_microseconds=unknown,
        uncovered_gpu_microseconds=0,
        cells=cells,
        read_at=END,
    )
    win = win.model_copy(update={"fingerprint": usage_window_fingerprint(win)})
    req = CaptureUsageWindow(
        id=uuid4(),
        query=q,
        expected_configuration_fingerprint=cfg.fingerprint,
        expected_source_fingerprint=src.fingerprint,
        ledger=head,
        manifests=(),
    )
    saved = StoredUsageWindow.model_construct(
        request=req, window=win, event_id=uuid4(), created_at=END
    )
    return saved.model_copy(update={"fingerprint": window_snapshot_fingerprint(saved)})


def proof(snapshot, gpu):
    target = next(c for c in snapshot.window.cells if c.gpu_uuid == gpu)
    trace = snapshot.window.configuration.trace
    request = SharedDayEvidenceRequest(
        node_id="node-a",
        snapshot_id=snapshot.request.id,
        expected_snapshot_fingerprint=snapshot.fingerprint,
        first_seq=3,
        last_seq=7,
    )

    def span(lo, hi, owners, all_known):
        return SharedDayInterval(
            gpu_uuid=gpu,
            start_at=START + timedelta(seconds=lo),
            end_at=START + timedelta(seconds=hi),
            confirmed_members=owners,
            all_owners_confirmed=all_known,
        )

    return hashed(
        SharedDayEvidence.model_construct(
            request=request,
            source_fingerprint="e" * 64,
            method_fingerprint=residency_fingerprint(
                trace.continuity.model_copy(update={"owner_accounting": "independent_users"}),
                trace.formation,
            ),
            identity_revision=7,
            as_of=END,
            original_cells=(target,),
            intervals=(
                span(0, 12, (A, B), True),
                span(12, 15, (B,), False),
                span(15, 20, (), False),
            ),
        )
    )


def hashed(value):
    return value.model_copy(update={"fingerprint": value.content_fingerprint()})


def selection(saved):
    window = saved.window
    totals = {}
    for c in window.cells:
        key = c.gpu_uuid, c.state, c.owner_id
        totals[key] = totals.get(key, 0) + c.microseconds
    rows = tuple(
        CoverageDuration(gpu_uuid=g, state=s, owner_id=m, microseconds=n)
        for (g, s, m), n in totals.items()
    )
    bucket = CoverageBucket(
        local_period_start=START.date(), start_at=START, end_at=END, durations=rows
    )
    rollup = hashed(
        SavedCoverageRollup.model_construct(
            grain="day",
            query=window.query,
            detail_scope="node",
            bucket_coverage="node_cells",
            snapshot_id=saved.request.id,
            snapshot_fingerprint=saved.fingerprint,
            source_prefix_complete=True,
            coverage="partial",
            recorded_microseconds=window.recorded_microseconds,
            verified_usage_microseconds=window.verified_usage_microseconds,
            total_usage_microseconds=None,
            buckets=(bucket,),
        )
    )
    reference = WeeklySourceDay(
        day=START.date(),
        snapshot_id=saved.request.id,
        snapshot_fingerprint=saved.fingerprint,
        rollup_fingerprint=rollup.fingerprint,
        coverage="partial",
    )
    return {"selected": saved, "selected_day": reference, "rollup": rollup}


def test_revised_base_shared_members_and_physical_time_replay():
    original = snapshot()
    base = selection(snapshot(revised=True))
    sources = proof(original, "GPU-A"), proof(original, "GPU-B")
    first = revise_shared_day(original=original, **base, evidence=sources[:1])
    result = revise_shared_day(original=original, **base, evidence=sources, previous=first)
    assert result == revise_shared_day(
        original=original, **base, evidence=(*reversed(sources), sources[0]), previous=result
    )
    assert result == revise_shared_day(
        original=original,
        **{**base, "rollup": aggregate_daily_rollup(base["rollup"])},
        evidence=sources,
    )
    assert result == SharedDayRevision.model_validate_json(result.model_dump_json())
    assert result.original_recorded_microseconds == 0
    assert (
        result.selected_recorded_microseconds == result.selected_verified_microseconds == 10_000_000
    )
    assert result.verified_microseconds == 34_000_000
    assert result.unknown_gpu_microseconds == 16_000_000
    assert result.coverage == "partial" and not result.quota_usage_available
    assert [result.verified_member_microseconds(x) for x in (A, B, C, uuid4())] == [
        24_000_000,
        30_000_000,
        10_000_000,
        0,
    ]
    with pytest.raises(ValueError, match="previously selected"):
        revise_shared_day(original=original, **base, evidence=sources[1:], previous=first)


def test_rejects_duplicate_cell_changed_method_and_previous_credit():
    original = snapshot()
    source = proof(original, "GPU-A")
    base = selection(original)
    with pytest.raises(ValueError, match="review budget"):
        revise_shared_day(original=original, **base, evidence=(source,) * 17)
    for changes in (
        {"method_fingerprint": "0" * 64},
        {"identity_revision": 8},
        {"request": source.request.model_copy(update={"node_id": "other"})},
    ):
        with pytest.raises(ValueError, match="original day and method"):
            revise_shared_day(
                original=original, **base, evidence=(hashed(source.model_copy(update=changes)),)
            )
    with pytest.raises(ValueError, match="overlaps or differs"):
        revise_shared_day(
            original=original,
            **base,
            evidence=(source, hashed(source.model_copy(update={"source_fingerprint": "f" * 64}))),
        )
    with pytest.raises(ValueError, match="overlaps or differs"):
        revise_shared_day(
            original=original, **selection(snapshot(revised=True, claimed=True)), evidence=(source,)
        )
    with pytest.raises(ValueError, match="binding differs"):
        revise_shared_day(
            original=original,
            **{
                **base,
                "selected_day": base["selected_day"].model_copy(
                    update={"rollup_fingerprint": "a" * 64}
                ),
            },
            evidence=(source,),
        )
