"""Only verified absent inventory yields presence incidents; unavailable sampling cannot."""

from datetime import UTC, datetime, timedelta

import pytest

from aris.modules.lyra.gpu_presence_history import advance_gpu_presence, initial_presence_position
from aris.modules.lyra.gpu_presence_schemas import (
    GpuPresenceFrame,
    GpuPresenceLabel,
    GpuPresencePosition,
)
from aris.modules.lyra.hardware_preview import SamplingIncidentPoint
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery

SOURCE = UsageArchiveHeadQuery(agent_id="presence-agent", node_id="presence-node")
BASE = datetime(2026, 12, 4, tzinfo=UTC)
NOW = BASE + timedelta(days=1)


def frame(seq, cards, *, seconds=None):
    return GpuPresenceFrame(
        source=SOURCE,
        point=SamplingIncidentPoint(
            source_seq=str(seq),
            source_fingerprint=f"{seq:064x}",
            sampled_at=BASE + timedelta(seconds=seconds if seconds is not None else 15 * (seq - 1)),
        ),
        quality="ok" if cards is not None else "unavailable",
        inventory=tuple(
            GpuPresenceLabel(gpu_uuid=f"card-{uuid}", index=index) for uuid, index in cards
        )
        if cards is not None
        else None,
    )


def folded(frames, *, restore_each=False):
    position = initial_presence_position(SOURCE, 1)
    incidents = {}
    for current in frames:
        before = canonical_trace(position)
        updated, changed = advance_gpu_presence(position, current, now=NOW)
        assert canonical_trace(position) == before
        position = (
            GpuPresencePosition.model_validate_json(canonical_trace(updated))
            if restore_each
            else updated
        )
        incidents.update(
            ((value.gpu.gpu_uuid, value.first_missing.source_seq), value) for value in changed
        )
    return position, tuple(incidents[key] for key in sorted(incidents))


def test_presence_merges_one_card_absence_and_retains_original_device_label_after_recovery():
    frames = (
        frame(1, [(0, 0), (1, 1)]),
        frame(2, [(0, 0)]),
        frame(3, [(0, 0)]),
        frame(4, [(0, 0), (1, 7)]),
        frame(5, [(0, 0), (1, 7)]),
    )
    result = folded(frames)
    assert folded(frames, restore_each=True) == result
    position, (incident,) = result
    assert incident.gpu.gpu_uuid == "card-1" and incident.gpu.index == 1
    assert incident.previous_present == frames[0].point
    assert incident.first_missing == frames[1].point and incident.last_missing == frames[2].point
    assert incident.independent_missing == 2 and incident.outcome == "recovered"
    assert incident.recovery == frames[3].point and incident.observation_lost is None
    assert position.cards[1].gpu.index == 7 and position.cards[1].open_incident is None
    healthy = folded(tuple(frame(i, [(0, 0), (1, 1)]) for i in range(1, 65)))
    assert not healthy[1] and len(healthy[0].cards) == 2
    _, two = folded((frame(1, [(0, 0), (1, 1)]), frame(2, []), frame(3, [])))
    assert len(two) == 2 and all(value.independent_missing == 2 for value in two)
    # Identical finalized frame replay is idempotent. Another frame with the
    # same point but different inventory must not silently change prior state.
    same, changed = advance_gpu_presence(position, frames[-1], now=NOW)
    assert same == position and not changed
    with pytest.raises(ValueError, match="independent"):
        advance_gpu_presence(position, frames[-1].model_copy(update={"inventory": ()}), now=NOW)


def test_sampling_failure_and_long_gap_end_presence_continuity_without_claiming_recovery():
    for interrupted in (frame(3, None), frame(3, [(0, 0)], seconds=400)):
        position, (incident,) = folded(
            (frame(1, [(0, 0), (1, 1)]), frame(2, [(0, 0)]), interrupted)
        )
        assert incident.outcome == "observation_gap" and incident.recovery is None
        assert incident.observation_lost == interrupted.point
        assert incident.last_missing.source_seq == "2" and incident.independent_missing == 1
        following = frame(4, [(0, 0)], seconds=415)
        position, changed = advance_gpu_presence(position, following, now=NOW)
        assert not changed and len(position.cards) == 1
        _, changed = advance_gpu_presence(
            position, frame(5, [(0, 0), (1, 1)], seconds=430), now=NOW
        )
        assert not changed  # A new baseline cannot manufacture a recovery.
    with pytest.raises(ValueError):
        GpuPresenceFrame(
            source=SOURCE, point=frame(1, []).point, quality="unavailable", inventory=()
        )
    empty, changed = advance_gpu_presence(
        initial_presence_position(SOURCE, 1), frame(1, []), now=NOW
    )
    assert not empty.cards and not changed
    # Appearance of a previously unknown UUID establishes a baseline only.
    state, changed = advance_gpu_presence(empty, frame(2, [(3, 8)]), now=NOW)
    assert len(state.cards) == 1 and not changed
    # Capture time uses ARIS's clock; source component boundaries retain the
    # already verified source clock instead of being relabelled or clipped.
    state, _ = advance_gpu_presence(
        initial_presence_position(SOURCE, 1), frame(1, [(0, 0)]), now=BASE - timedelta(seconds=1)
    )
    _, (observed,) = advance_gpu_presence(state, frame(2, []), now=BASE - timedelta(seconds=1))
    assert observed.first_missing.sampled_at > observed.recorded_at


def test_presence_rejects_wrong_source_clock_and_unbounded_tracking_without_mutating_progress():
    original, _ = folded((frame(1, [(0, 0)]),))
    for bad in (
        frame(2, [(0, 0)], seconds=0),
        frame(1, []),
        frame(2, [(0, 0)]).model_copy(
            update={"source": SOURCE.model_copy(update={"node_id": "other"})}
        ),
    ):
        with pytest.raises(ValueError):
            advance_gpu_presence(original, bad, now=NOW)
    with pytest.raises(ValueError):
        advance_gpu_presence(original, frame(2, []), now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        advance_gpu_presence(
            original.model_copy(update={"fingerprint": "f" * 64}), frame(2, []), now=NOW
        )
    with pytest.raises(ValueError):
        frame(2, [(0, 1), (0, 2)])
    with pytest.raises(ValueError):
        frame(2, [(0, 1), (1, 1)])
    first = frame(1, [(i, i) for i in range(64)])
    second = frame(2, [(i + 64, i) for i in range(64)])
    state, _ = folded((first, second))
    assert len(state.cards) == 128
    before = canonical_trace(state)
    with pytest.raises(ValueError):
        advance_gpu_presence(state, frame(3, [(i + 128, i) for i in range(64)]), now=NOW)
    assert canonical_trace(state) == before


def test_existing_scan_defers_inventory_conflicts_and_resumes_presence_from_its_original_cursor():
    from aris.modules.lyra.sampling_history import (
        advance_sampling_history,
        advance_sampling_with_presence,
        initial_sampling_position,
    )
    from aris.modules.lyra.sampling_history_schemas import SamplingScanPosition
    from tests.test_hardware_preview import BASE as SCAN_BASE
    from tests.test_hardware_preview import inputs

    def scan(specs, page, observations=None):
        if observations is None:
            _, _, batches = inputs(specs)
            frames = tuple(frame for batch in batches for frame in batch.observations)
        else:
            frames = observations
        source = UsageArchiveHeadQuery(
            agent_id=frames[0].reference.agent_id, node_id=frames[0].reference.node_id
        )
        position = initial_sampling_position(source, 1, 180)
        changed = {}
        for offset in range(0, len(frames), page):
            selected = frames[offset : offset + page]
            position, quality, incidents = advance_sampling_with_presence(
                position,
                tuple(value.reference for value in selected),
                selected,
                now=SCAN_BASE + timedelta(hours=1),
            )
            assert not quality
            position = SamplingScanPosition.model_validate_json(canonical_trace(position))
            changed.update(
                ((value.gpu.gpu_uuid, value.first_missing.source_seq), value) for value in incidents
            )
        return position, tuple(changed.values()), frames, source

    specs = [{}, {"no_gpu": True}, {"no_gpu": True}, {}, {}]
    whole, incidents, frames, source = scan(specs, 128)
    resumed, again, _, _ = scan(specs, 1, frames)
    assert resumed == whole and again == incidents
    assert len(incidents) == 1 and incidents[0].independent_missing == 2
    assert incidents[0].outcome == "recovered" and incidents[0].recovery.source_seq == "4"
    assert whole.presence_pending.point.source_seq == "5"
    with pytest.raises(ValueError, match="matching scanner"):
        advance_sampling_history(whole, (), (), now=SCAN_BASE + timedelta(hours=1))
    # Conflicting same-component frames are quarantined by the existing scanner
    # before they can turn a tentative missing/recovery point into history.
    _, conflicted, _, _ = scan([{}, {"no_gpu": True}, {"gpu_seconds": 15}, {}], 1)
    assert not conflicted
    # Turning this candidate on after an existing scan starts at its durable
    # next sequence; its earlier missing inventory is never silently backfilled.
    before = initial_sampling_position(source, 1, 180)
    before, _ = advance_sampling_history(
        before,
        tuple(frame.reference for frame in frames[:2]),
        frames[:2],
        now=SCAN_BASE + timedelta(hours=1),
    )
    assert '"presence"' not in canonical_trace(before)
    later, _, changed = advance_sampling_with_presence(
        before,
        tuple(frame.reference for frame in frames[2:]),
        frames[2:],
        now=SCAN_BASE + timedelta(hours=1),
    )
    assert later.presence.first_seq == 3 and not changed
