from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from aris.apps.composition import weekly_retention
from aris.apps.composition.shared_day_retention import protect_next_shared_context
from aris.apps.composition.verified_week_retention import retire_verified_week_batch
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.day_provenance import SharedCellInventory, capture_day_provenance
from aris.modules.lyra.retained_day_source import (
    retained_day_sources_in_transaction,
    unsealed_shared_days_in_transaction,
)
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from aris.modules.vega.storage_schemas import ArchiveContextSample, RetentionPrefixPreview
from tests import test_shared_day_revision as daily
from tests.test_member_portal_core import members as members
from tests.test_sealed_week_reader import event
from tests.test_verified_week_retirement import (
    admin_state,
    derivations,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "verified_week",
]


def test_distinct_original_gpu_cells_require_all_and_survive_header_compaction(
    members, monkeypatch
):
    manager, admin, _, _ = members
    snap = daily.snapshot()
    id = snap.request.id
    refs = {id: (snap.window.query, snap.fingerprint)}
    actor = ActorContext(actor_id=admin, request_id="shared-retention-fixture")
    first, other = (daily.proof(snap, gpu) for gpu in ("GPU-A", "GPU-B"))
    second = daily.hashed(
        other.model_copy(
            update={"request": other.request.model_copy(update={"first_seq": 8, "last_seq": 12})}
        )
    )
    with manager.sessions.begin() as db:
        event(db, snap.event_id, snap.created_at)
        UsageWindowRepository(db).append(snap)

    def capture():
        with manager.sessions() as db:
            sources = retained_day_sources_in_transaction(
                db, "node-a", refs, include_session_context=False
            )
            return sources[id], unsealed_shared_days_in_transaction(db, sources.values())

    source, missing = capture()
    assert missing == {id} and source.shared_count == 2
    assert capture_day_provenance(snap).shared_inventory == source.shared_inventory
    monkeypatch.setattr(
        UsageWindowRepository, "retained", lambda *a: pytest.fail("reread immutable day body")
    )
    with manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(first, actor, daily.END)
    assert capture()[1] == {id}
    with manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(second, actor, daily.END)
    assert capture()[1] == set()
    wrong = replace(
        source,
        shared_inventory=SharedCellInventory.of(
            (
                ("GPU-A", daily.START),
                ("GPU-B", daily.START + timedelta(seconds=1)),
            )
        ),
    )
    with manager.sessions() as db:
        assert unsealed_shared_days_in_transaction(db, [wrong]) == {id}


def test_prepared_week_payload_rechecks_explicit_original_cell_inventory(
    verified_week, monkeypatch
):
    schedules, plan, request, archive, *_ = verified_week
    before = archive.head(request.batch.source)
    real = weekly_retention.retained_day_sources_in_transaction
    marker = SharedCellInventory.of((("synthetic-gpu", daily.START),))

    def incomplete(*args, **kwargs):
        values = real(*args, **kwargs)
        id = next(iter(values))
        return {**values, id: replace(values[id], shared_inventory=marker)}

    monkeypatch.setattr(weekly_retention, "retained_day_sources_in_transaction", incomplete)
    captured = weekly_retention.preview_week_retention(schedules, plan, request.week)
    assert len(captured.unsealed_shared_days) == 1 and captured.protected_shared_detail_ids
    assert (
        "historical_shared_cells_unsealed" in captured.blockers and captured.payload_prefix is None
    )
    with pytest.raises(DomainError) as denied:
        retire_verified_week_batch(
            schedules, plan, PayloadRetirementContext(request_id="stale-payload"), request
        )
    assert denied.value.code == "CONFLICT" and archive.head(request.batch.source) == before


def test_outgoing_prefix_keeps_last_possible_compute_flank_until_replaced():
    end = daily.END
    prefix = RetentionPrefixPreview(first_seq=1, through_seq=5, stop_reason="batch_limit")

    def sample(seq, delta=None):
        return ArchiveContextSample(
            seq=seq,
            received_at=end - timedelta(seconds=1),
            telemetry=delta is not None,
            compute_at=end + timedelta(seconds=delta) if delta is not None else None,
        )

    archive = Mock()
    rows = [sample(1, -10), sample(2), sample(3, -5), sample(4), sample(5), sample(6, 0)]
    archive.context_samples_in_transaction.return_value = rows
    limited = protect_next_shared_context(None, archive, None, prefix, end, None)
    assert (limited.first_seq, limited.through_seq, limited.stopped_before_seq) == (1, 2, 3)
    archive.context_samples_in_transaction.return_value = [*rows[:-1], sample(6, -1)]
    assert protect_next_shared_context(None, archive, None, prefix, end, None) == prefix
    # An arbitrary stretch of heartbeat-only receipts cannot pin an unreachable flank forever.
    archive.context_samples_in_transaction.return_value = [
        *rows[:5],
        *(sample(i) for i in range(6, 517)),
    ]
    assert protect_next_shared_context(None, archive, None, prefix, end, None) == prefix


def test_day_exit_requires_the_current_candidate_for_that_exact_snapshot(
    verified_week, monkeypatch
):
    from aris.apps.composition import day_detail_retention as details
    from aris.modules.lyra.day_detail_repo import DayDetailRepository
    from aris.modules.vega.storage_schemas import ObservedWindowStorage
    from tests.test_day_detail_retirement import prepare

    schedules, plan, _, _, target, context, maintenance, *_ = prepare(verified_week)
    preview = weekly_retention.preview_week_retention(schedules, plan, target.week)
    preview = preview.model_copy(
        update={
            "blockers": (),
            "protected_shared_detail_ids": (target.snapshot_id,),
            "observations": ObservedWindowStorage(
                messages=0, late_arrivals=0, first_seq=None, last_seq=None
            ),
        }
    )
    monkeypatch.setattr(details, "week_retention_in_transaction", lambda *a, **kw: preview)
    monkeypatch.setattr(
        details, "reviewed_shared_detail_ids_in_transaction", lambda *a, **kw: frozenset()
    )

    def retire(selected=target):
        return details.retire_verified_day_detail(
            schedules, plan, maintenance, context, selected, transaction_timeout_ms=30000
        )

    with pytest.raises(DomainError) as absent:
        retire()
    assert absent.value.code == "SHARED_DAY_DETAIL_REQUIRED"
    with schedules.sessions() as db:
        assert DayDetailRepository(db).completed(target.snapshot_id) is None
        assert UsageWindowRepository(db).get(target.snapshot_id) is not None
    monkeypatch.setattr(
        details, "reviewed_shared_detail_ids_in_transaction", lambda *a, **kw: {target.snapshot_id}
    )
    # A compatible review for the old selection alone cannot release the original
    # once a same-day ordinary revision also needs those shared intervals.
    from aris.modules.nova.report_correction_maintenance import CorrectionDayMaintenance

    real_inventory = details.report_correction_maintenance_in_transaction
    later_snapshot = uuid4()

    def with_ordinary_candidate(db, definition, original, **kwargs):
        result = real_inventory(db, definition, original, **kwargs)
        item = next(
            item
            for item in result.day_targets(definition, original)
            if item.target.snapshot_id == target.snapshot_id
        )
        candidate = CorrectionDayMaintenance(
            target=item.target.model_copy(update={"snapshot_id": later_snapshot}),
            source=item.source.model_copy(update={"snapshot_id": later_snapshot}),
        )
        return replace(result, candidates=(candidate,))

    monkeypatch.setattr(
        details, "report_correction_maintenance_in_transaction", with_ordinary_candidate
    )
    preview = preview.model_copy(
        update={"protected_shared_detail_ids": (target.snapshot_id, later_snapshot)}
    )
    for departure in (target, target.model_copy(update={"snapshot_id": later_snapshot})):
        with pytest.raises(DomainError) as old_review:
            retire(departure)
        assert old_review.value.code == "SHARED_DAY_DETAIL_REQUIRED"
    monkeypatch.setattr(
        details,
        "reviewed_shared_detail_ids_in_transaction",
        lambda *a, **kw: {target.snapshot_id, later_snapshot},
    )
    assert not retire().duplicate and retire().duplicate
    monkeypatch.setattr(
        details,
        "week_retention_in_transaction",
        lambda *a, **kw: preview.model_copy(update={"blockers": ("selected_day_ledger_changed",)}),
    )
    with pytest.raises(DomainError) as changed:
        retire()
    assert changed.value.code == "CONFLICT"


def test_legacy_window_worker_cannot_erase_another_plans_shared_natural_day(members):
    from aris.modules.lyra.window_retirement_service import WindowDetailMaintenance

    manager, *_ = members
    saved = daily.snapshot()
    plan = Mock(
        trace=saved.window.configuration.trace, timezone="UTC", source=saved.window.source.query
    )
    with manager.sessions.begin() as db:
        event(db, saved.event_id, saved.created_at)
        UsageWindowRepository(db).append(saved)
    with manager.sessions.begin() as db:
        assert (
            WindowDetailMaintenance._retire_one(db, Mock(), plan, saved.request.id, 1, daily.END)
            is None
        )
        assert UsageWindowRepository(db).get(saved.request.id) == saved
