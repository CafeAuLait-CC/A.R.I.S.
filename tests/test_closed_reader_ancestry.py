"""Historical closed receipts may belong to a preceding configured schedule."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.daily_coverage import verify_daily_coverage
from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig, run_tick
from aris.apps.ops.weekly_retention import WeeklyRetentionConfig, automatic_retention_runner
from aris.core.contracts import DomainError
from aris.modules.lyra.closed_ledger_models import ClosedLedgerWorkRow
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerRetentionReader
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from tests.test_closed_ledger_prefix import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared_closed,
    source_weekly_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]


def two_closed_schedules(state, settings):
    schedules, definition, incoming, _, _, clock, *_ = state
    first_week = incoming.week - timedelta(days=7)
    earlier = definition.model_copy(
        update={
            "calendar": definition.calendar.model_copy(
                update={
                    "namespace": "fixture-earlier-closed-reader",
                    "first_week": first_week,
                }
            )
        }
    )
    assert earlier.id != definition.id
    configuration = WeeklyCoverageConfig(
        enabled=True,
        environment="test",
        database_url=settings.database_url,
        plans=(earlier,),
        transaction_timeout_ms=30000,
    )
    for _ in range(64):
        result = run_tick(configuration, schedules, clock=schedules.clock)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Earlier unknown week did not produce its real seven-day report")
    for day in schedules.evidence_review(earlier, first_week).pending_days:
        verify_daily_coverage(schedules, earlier, day, record=True, transaction_timeout_ms=30000)
    retention = automatic_retention_runner(
        WeeklyRetentionConfig(
            enabled=True,
            database_url=settings.database_url,
            plans=(earlier,),
            day_details_enabled=True,
            derivation_artifacts_enabled=True,
            ledger_operation_artifacts_enabled=True,
            ledger_entry_artifacts_enabled=True,
            daily_aggregate_artifacts_enabled=True,
            ledger_prefix_rows_enabled=True,
        ),
        schedules.sessions,
        clock=schedules.clock,
    )
    for _ in range(32):
        retention.drain()
        with schedules.sessions() as db:
            first = db.scalar(select(ClosedLedgerWorkRow))
            if first is not None and first.state == "completed":
                first_id = UUID(first.work_id)
                assert first.through_revision == 0
                assert ClosedLedgerRepository(db).boundary("node-a") is None
                break
    else:
        pytest.fail("Earlier real empty week did not close through the original workflow")
    schedules, _, clock, closed = prepared_closed(state)
    assert closed.discover() == 1
    for _ in range(20):
        result = closed.step()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Later real source week did not close")
    plan = closed.plans[0]
    earlier_plan = DerivationRetentionPlan(
        plan_id=earlier.id,
        definition_fingerprint=earlier.fingerprint,
        source=plan.source,
        timezone=plan.timezone,
    )
    return schedules, plan, earlier_plan, first_id


def test_actual_cross_plan_ancestor_returns_current_boundary_and_exact_historical_receipt(
    verified_week,
    settings,
):
    schedules, current_plan, earlier_plan, first_id = two_closed_schedules(verified_week, settings)
    reader = ClosedLedgerRetentionReader()
    with schedules.sessions() as db:
        current = reader.read_in_transaction(db, current_plan)
        assert current is not None and current.receipt.through_revision > 0
        current_row = ClosedLedgerRepository(db).work(current.receipt.work_id)
        assert current_row is not None and UUID(current_row.prior_work_id) == first_id
        assert reader.read_in_transaction(db, earlier_plan) is None
        ancestor = reader.read_in_transaction(db, earlier_plan, work_id=first_id)
        assert ancestor is not None
        assert ancestor.boundary == current.boundary
        assert ancestor.receipt.work_id == first_id and ancestor.receipt.through_revision == 0
        assert ancestor.plan == earlier_plan
        assert current_row.prior_receipt_fingerprint == ancestor.receipt.fingerprint
        assert (
            reader.read_in_transaction(
                db,
                earlier_plan,
                work_id=first_id,
                expected_receipt_fingerprint=ancestor.receipt.fingerprint,
            )
            == ancestor
        )
        for changed in (
            earlier_plan.model_copy(update={"definition_fingerprint": "f" * 64}),
            earlier_plan.model_copy(update={"plan_id": uuid4()}),
            earlier_plan.model_copy(
                update={
                    "source": earlier_plan.source.model_copy(update={"agent_id": "other-agent"})
                }
            ),
            earlier_plan.model_copy(update={"timezone": "America/Vancouver"}),
        ):
            with pytest.raises(DomainError, match="Requested closed prefix plan differs"):
                reader.read_in_transaction(db, changed, work_id=first_id)
        with pytest.raises(DomainError, match="outside the closed prefix"):
            reader.read_in_transaction(db, earlier_plan, work_id=uuid4())
        with pytest.raises(DomainError, match="Requested closed receipt fingerprint differs"):
            reader.read_in_transaction(
                db, earlier_plan, work_id=first_id, expected_receipt_fingerprint="f" * 64
            )
    # Real completed receipts are immutable in SQL as well: malformed links,
    # chronology and revision cannot replace the authenticated ancestor chain.
    for change in (
        {"prior_work_id": str(uuid4())},
        {"prior_receipt_fingerprint": "f" * 64},
        {"covered_since": current.receipt.sealed_before},
        {"through_revision": current.receipt.through_revision + 1},
        {"canonical_proof": "{}"},
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(
                update(ClosedLedgerWorkRow)
                .where(ClosedLedgerWorkRow.work_id == str(current.receipt.work_id))
                .values(**change)
            )
    with schedules.sessions() as db:
        assert reader.read_in_transaction(db, earlier_plan, work_id=first_id) == ancestor
