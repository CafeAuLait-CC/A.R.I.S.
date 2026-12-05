"""Day-grain successors preserve reports while actually discarding gap identities."""

import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import LargeBinary, cast, create_engine, delete, event, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import RoleBinding
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.coverage_rollup import CoverageBucket, CoverageDuration, SavedCoverageRollup
from aris.modules.lyra.daily_aggregate_models import (
    DailyAggregateRetirementRow,
    DailyAggregateWorkRow,
)
from aris.modules.lyra.daily_aggregate_repo import DailyAggregateRepository
from aris.modules.lyra.daily_aggregate_schemas import (
    DailyAggregateRetirement,
    DailyAggregateSuccessor,
    aggregate_daily_rollup,
    aggregate_marker,
)
from aris.modules.lyra.daily_aggregate_service import DailyAggregateArtifactMaintenance
from aris.modules.lyra.daily_rollup_models import DailyUsageRollupRow
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.daily_session_occupancy import (
    DailyRetainedGapTotal,
    DailySessionOccupancy,
    RetainedSessionGap,
)
from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader
from aris.modules.lyra.session_occupancy import SessionOccupancyRule
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.weekly_from_daily import WeeklyFromDailyQuery, weekly_from_daily
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_schemas import UsageWindowQuery
from tests.test_derivation_retirement import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared,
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


def test_explicit_successor_sums_by_day_owner_gpu_without_retaining_interval_identifiers():
    start = datetime(2026, 11, 16, tzinfo=UTC)
    owners = uuid4(), uuid4()
    gaps = tuple(
        RetainedSessionGap(
            owner_id=owners[index % 2],
            gpu_uuid="gpu-" + str(index % 3),
            start_at=start + timedelta(seconds=100 * index + 10, microseconds=123456),
            end_at=start + timedelta(seconds=100 * index + 40, microseconds=654321),
            before_entry_id=uuid4(),
            after_entry_id=uuid4(),
            source_fingerprint="a" * 64,
            identity_fingerprint="b" * 64,
        )
        for index in range(12)
    )
    for evidence in (None, (False, 123), (True, 0)):
        session = (
            None
            if evidence is None
            else DailySessionOccupancy(
                start_at=start,
                end_at=start + timedelta(days=1),
                rule=SessionOccupancyRule(),
                adjacent_context_loaded=evidence[0],
                history_fingerprint="c" * 64,
                evidence_fingerprint="d" * 64,
                recorded_microseconds=1000000,
                unverified_gap_microseconds=evidence[1],
                retained_gaps=gaps,
            )
        )
        value = SavedCoverageRollup(
            grain="day",
            query=UsageWindowQuery(
                node_id="node-a", start_at=start, end_at=start + timedelta(days=1), timezone="UTC"
            ),
            detail_scope="node",
            bucket_coverage="node_cells",
            snapshot_id=uuid4(),
            snapshot_fingerprint="e" * 64,
            source_prefix_complete=False,
            coverage="partial",
            recorded_microseconds=1000000,
            verified_usage_microseconds=1000000,
            total_usage_microseconds=None,
            buckets=(
                CoverageBucket(
                    local_period_start=start.date(),
                    start_at=start,
                    end_at=start + timedelta(days=1),
                    durations=(
                        CoverageDuration(
                            gpu_uuid="gpu-0",
                            state="recorded",
                            owner_id=owners[0],
                            microseconds=1000000,
                        ),
                    ),
                ),
            ),
            daily_session=session,
            fingerprint="0" * 64,
        )
        value = value.model_copy(update={"fingerprint": value.content_fingerprint()})
        result = aggregate_daily_rollup(value)
        assert result.source_summary_fingerprint == value.fingerprint
        assert (
            result.fingerprint != value.fingerprint
            and result.fingerprint == result.content_fingerprint()
        )
        assert result.buckets == value.buckets and result.total_usage_microseconds is None
        assert "retained_gaps" not in canonical_trace(result) and "entry_id" not in canonical_trace(
            result
        )
        assert all(str(gap.before_entry_id) not in canonical_trace(result) for gap in gaps)
        if session:
            assert result.daily_session.retained_totals == session.retained_totals
            assert result.daily_session.retained_microseconds == session.retained_microseconds
            assert len(result.daily_session.retained_totals) == 6
            assert result.daily_session.evidence_state == (
                "partial" if evidence[1] or not evidence[0] else "assessed"
            )
        else:
            assert result.daily_session is None
        with pytest.raises(ValueError):
            DailyAggregateSuccessor.model_validate(
                {**result.model_dump(), "fingerprint": value.fingerprint}
            )
        reader = SavedDailySummaryReader(SimpleNamespace(clock=lambda: start + timedelta(days=2)))
        original_owners = reader._view(value, None, "node", include_owner_usage=True)
        successor_owners = reader._view(result, None, "node", include_owner_usage=True)
        assert original_owners == successor_owners
        if session is not None:
            assert sum(row.retained_gap_microseconds for row in successor_owners.owner_usage) == (
                session.retained_microseconds
            )


def ready(state):
    schedules, definition, incoming, _, clock, previous = prepared(state)
    maintenance = DailyAggregateArtifactMaintenance(
        schedules.sessions, tuple(previous.plans.values()), enabled=True, clock=schedules.clock
    )
    return schedules, definition, incoming, clock, maintenance


@pytest.mark.parametrize(
    "verified_week", [{"session_occupancy": True}, {"session_occupancy": None}], indirect=True
)
def test_successors_keep_old_weekly_and_personal_summary_outputs_without_ledger_or_gap_details(
    verified_week,
):
    schedules, definition, incoming, clock, maintenance = ready(verified_week)
    query = WeeklyFromDailyQuery(
        node_id="node-a", week=incoming.week, timezone=definition.calendar.timezone
    )

    def canonical_text_bytes(db):
        # Count actual stored UTF-8 TEXT columns, including both stored markers.
        # No receipt-size fields or production savings formula are used here.
        def size(column):
            if db.get_bind().dialect.name == "postgresql":
                return func.octet_length(column)
            return func.length(cast(column, LargeBinary))

        scope = tuple(str(id) for id in ids)
        original = db.scalar(
            select(func.coalesce(func.sum(size(DailyUsageRollupRow.canonical_rollup)), 0)).where(
                DailyUsageRollupRow.snapshot_id.in_(scope)
            )
        )
        successor = db.scalar(
            select(
                func.coalesce(
                    func.sum(
                        size(DailyAggregateRetirementRow.canonical_aggregate)
                        + size(DailyAggregateRetirementRow.canonical_receipt)
                        + size(DailyAggregateRetirementRow.canonical_tombstone)
                    ),
                    0,
                )
            ).where(DailyAggregateRetirementRow.snapshot_id.in_(scope))
        )
        return original + successor

    with schedules.sessions() as db:
        ids = tuple(
            UUID(id)
            for id in db.scalars(
                select(DailyUsageRollupRow.snapshot_id).order_by(DailyUsageRollupRow.snapshot_id)
            )
        )
        old = DailyUsageRollupRepository(db).get("node-a", ids)
        report = weekly_from_daily(query, tuple(old.values()))
        before_text_bytes = canonical_text_bytes(db)
    assert maintenance.discover() == 1 and maintenance.discover() == 0
    disabled = DailyAggregateArtifactMaintenance(
        schedules.sessions, tuple(maintenance.plans.values())
    )
    assert (
        disabled.discover() == 0
        and disabled.next_due_at() is None
        and disabled.run_once()["state"] == "idle"
    )
    for _ in range(9):
        result = maintenance.run_once()
        assert result["state"] in {"ready", "completed"}, result
        if result["state"] == "completed":
            break
    else:
        pytest.fail("Daily aggregate succession did not finish")
    assert maintenance.next_due_at() is None and maintenance.run_once()["state"] == "idle"
    engine = schedules.sessions.kw["bind"]

    def only_daily(conn, cursor, sql, *args):
        assert not any(
            table in sql.lower()
            for table in ("agent_messages", "usage_ledger_", "usage_window_snapshots")
        )

    event.listen(engine, "before_cursor_execute", only_daily)
    try:
        with schedules.sessions() as db:
            new = DailyUsageRollupRepository(db).get("node-a", ids)
            assert all(isinstance(day, DailyAggregateSuccessor) for day in new.values())
            assert weekly_from_daily(query, tuple(new.values())) == report
            for id, value in new.items():
                before = old[id]
                assert value.source_summary_fingerprint == before.fingerprint
                assert value.snapshot_fingerprint == before.snapshot_fingerprint
                assert "retained_gaps" not in canonical_trace(
                    value
                ) and "before_entry_id" not in canonical_trace(value)
            reader = SavedDailySummaryReader(
                UsageWindowReader(schedules.sessions, clock=schedules.clock)
            )
            for id, value in new.items():
                for owner in (None, definition.calendar.owner_id):
                    mode = "mine" if owner else "node"
                    assert reader._view(value, owner, mode) == reader._view(old[id], owner, mode)
                    if mode == "node":
                        assert reader._view(
                            value, owner, mode, include_owner_usage=True
                        ) == reader._view(old[id], owner, mode, include_owner_usage=True)
    finally:
        event.remove(engine, "before_cursor_execute", only_daily)
    with schedules.sessions() as db:
        work_id = UUID(db.scalar(select(DailyAggregateWorkRow.work_id)))
        saved_net = db.scalar(
            select(DailyAggregateWorkRow.net_removed_bytes).where(
                DailyAggregateWorkRow.work_id == str(work_id)
            )
        )
        assert saved_net == before_text_bytes - canonical_text_bytes(db)
        proof = maintenance.verify_in_transaction(db, work_id)
        assert (
            len(proof.days) == 7
            and proof.report_fingerprint == incoming.expected_report_fingerprint
        )
        assert proof.fingerprint == proof.content_fingerprint()
        markers = tuple(db.scalars(select(DailyUsageRollupRow.canonical_rollup)))
        assert all(
            json.loads(raw)["assessment_scope"] == "retired_daily_rollup_detail" for raw in markers
        )
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        db.execute(text("UPDATE usage_daily_rollups SET canonical_rollup='{}'"))
    with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
        db.execute(text("DELETE FROM usage_daily_aggregate_retirements"))
    with pytest.raises(RuntimeError, match="aggregate history prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0085")
    reader = SavedDailySummaryReader(
        UsageWindowReader(schedules.sessions, clock=schedules.clock, personal_node_projection=True)
    )
    actor = ActorContext(actor_id=definition.calendar.owner_id, request_id="aggregate-member")
    with schedules.sessions() as db:
        own = reader.read_in_transaction(db, actor, ids[0], node_id="node-a", mode="mine")
        assert all(row.owner_id == actor.actor_id for row in own.durations)
    with schedules.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(actor.actor_id)))
    with schedules.sessions() as db, pytest.raises(DomainError) as denied:
        reader.read_in_transaction(db, actor, ids[0], node_id="node-a", mode="mine")
    assert denied.value.status == 403


def test_gap_sql_exact_microseconds_owner_gpu_and_duplicate_rejection(database_url, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "day_aggregate_migration", Path("migrations/versions/0086_daily_aggregate_successors.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    owner_id = str(uuid4())
    raw = {
        "daily_session": {
            "retained_gaps": [
                {
                    "owner_id": owner_id,
                    "gpu_uuid": "g1",
                    "start_at": "2026-11-16T00:00:10.123456Z",
                    "end_at": "2026-11-16T00:00:40.654321Z",
                },
                {
                    "owner_id": owner_id,
                    "gpu_uuid": "g1",
                    "start_at": "2026-11-16T01:00:40.000001+01:00",
                    "end_at": "2026-11-16T01:00:50.999999+01:00",
                },
                {
                    "owner_id": owner_id,
                    "gpu_uuid": "g2",
                    "start_at": "2026-11-16T00:01:00Z",
                    "end_at": "2026-11-16T00:01:30Z",
                },
            ]
        }
    }
    totals = {}
    for gap in raw["daily_session"]["retained_gaps"]:
        duration = (
            datetime.fromisoformat(gap["end_at"]) - datetime.fromisoformat(gap["start_at"])
        ) // timedelta(microseconds=1)
        totals[gap["gpu_uuid"]] = totals.get(gap["gpu_uuid"], 0) + duration
    good = [
        {"owner_id": owner_id, "gpu_uuid": gpu, "microseconds": amount}
        for gpu, amount in totals.items()
    ]
    engine = create_engine(database_url)
    try:
        with engine.connect() as db:
            monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: db))
            sql = text(
                "SELECT CASE WHEN ("
                + module.gap_totals("CAST(:old AS TEXT)", "CAST(:new AS TEXT)")
                + ") THEN 1 ELSE 0 END"
            )
            cases = (
                good,
                [{**good[0], "microseconds": good[0]["microseconds"] + 1}, good[1]],
                [{**good[0], "owner_id": str(uuid4())}, good[1]],
                [*good, good[0]],
                [{**good[0], "before_entry_id": str(uuid4())}, good[1]],
            )
            for index, rows in enumerate(cases):
                assert db.scalar(
                    sql,
                    {
                        "old": json.dumps(raw),
                        "new": json.dumps({"daily_session": {"retained_totals": rows}}),
                    },
                ) == int(index == 0)
            earlier = module.instant("CAST(:earlier AS TEXT)")
            later = module.instant("CAST(:later AS TEXT)")
            assert (
                db.scalar(
                    text(f"SELECT CASE WHEN {earlier}<{later} THEN 1 ELSE 0 END"),
                    {
                        "earlier": "2026-11-16T00:00:00.000000Z"
                        if db.dialect.name == "postgresql"
                        else "2026-11-16 00:00:00.000000",
                        "later": "2026-11-16T01:00:00.000001+01:00",
                    },
                )
                == 1
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("verified_week", [{"session_occupancy": True}], indirect=True)
def test_exact_retention_deadline_sql_guard_atomic_rollback_and_explicit_retry(
    verified_week, monkeypatch
):
    schedules, definition, incoming, clock, previous = ready(verified_week)
    plan = next(iter(previous.plans.values())).model_copy(update={"keep_complete_weeks": 2})
    service = DailyAggregateArtifactMaintenance(
        schedules.sessions, (plan,), enabled=True, clock=schedules.clock
    )
    assert service.discover() == 1
    assert service.run_once()["state"] == "waiting"
    due = plan.eligible_at(incoming.week)
    assert service.next_due_at() == due and service.run_once()["state"] == "idle"
    clock["now"] = due
    with schedules.sessions() as db:
        original = tuple(
            db.scalars(
                select(DailyUsageRollupRow.canonical_rollup).order_by(
                    DailyUsageRollupRow.snapshot_id
                )
            )
        )
    append = DailyAggregateRepository.append

    def wrong_gap(self, value, receipt):
        session = value.daily_session
        assert session is not None
        changed = session.model_copy(
            update={
                "retained_totals": (
                    DailyRetainedGapTotal(
                        owner_id=definition.calendar.owner_id,
                        gpu_uuid="invented-gpu",
                        microseconds=1,
                    ),
                )
            }
        )
        invalid = value.model_copy(update={"daily_session": changed})
        invalid = DailyAggregateSuccessor.model_validate(
            {**invalid.model_dump(), "fingerprint": invalid.content_fingerprint()}
        )
        cap = receipt.model_copy(
            update={
                "aggregate_fingerprint": invalid.fingerprint,
                "aggregate_body_bytes": len(canonical_trace(invalid).encode()),
            }
        )
        cap = DailyAggregateRetirement.model_validate(
            {**cap.model_dump(), "fingerprint": cap.content_fingerprint()}
        )
        append(self, invalid, cap)

    with monkeypatch.context() as patch:
        patch.setattr(DailyAggregateRepository, "append", wrong_gap)
        assert service.run_once()["state"] == "failed"
    with schedules.sessions() as db:
        row = db.scalar(select(DailyAggregateWorkRow))
        work_id = UUID(row.work_id)
        stamp = utc(row.updated_at)
        assert row.retired_count == 0 and row.failures == 1
        assert not tuple(db.scalars(select(DailyAggregateRetirementRow.snapshot_id)))
        assert (
            tuple(
                db.scalars(
                    select(DailyUsageRollupRow.canonical_rollup).order_by(
                        DailyUsageRollupRow.snapshot_id
                    )
                )
            )
            == original
        )
    with pytest.raises(DomainError):
        service.retry(work_id, stamp - timedelta(microseconds=1))
    service.retry(work_id, stamp)

    def hidden_detail(self, value, receipt):
        raw = value.model_dump(mode="json")
        raw["daily_session"]["retained_gaps"] = [
            {"before_entry_id": str(uuid4()), "after_entry_id": str(uuid4())}
        ]
        body = json.dumps(raw, sort_keys=True, separators=(",", ":"))
        cap = receipt.model_copy(update={"aggregate_body_bytes": len(body.encode())})
        cap = DailyAggregateRetirement.model_validate(
            {**cap.model_dump(), "fingerprint": cap.content_fingerprint()}
        )
        self.db.add(
            DailyAggregateRetirementRow(
                snapshot_id=str(value.snapshot_id),
                work_id=str(cap.work_id),
                source_summary_fingerprint=cap.source_summary_fingerprint,
                aggregate_fingerprint=value.fingerprint,
                fingerprint=cap.fingerprint,
                original_body_bytes=cap.original_body_bytes,
                retired_at=cap.retired_at,
                canonical_aggregate=body,
                canonical_receipt=canonical_trace(cap),
                canonical_tombstone=aggregate_marker(cap),
            )
        )
        self.db.flush()

    with monkeypatch.context() as patch:
        patch.setattr(DailyAggregateRepository, "append", hidden_detail)
        assert service.run_once()["state"] == "failed"
    with schedules.sessions() as db:
        row = db.scalar(select(DailyAggregateWorkRow))
        assert row.retired_count == 0 and not tuple(
            db.scalars(select(DailyAggregateRetirementRow.snapshot_id))
        )
        stamp = utc(row.updated_at)
    service.retry(work_id, stamp)
    engine = schedules.sessions.kw["bind"]

    def fail_audit(conn, cursor, sql, *args):
        if sql.startswith("INSERT INTO audit_logs"):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "fixture audit failure", 503)

    event.listen(engine, "before_cursor_execute", fail_audit)
    try:
        assert service.run_once()["state"] == "waiting"
    finally:
        event.remove(engine, "before_cursor_execute", fail_audit)
    with schedules.sessions() as db:
        assert not tuple(db.scalars(select(DailyAggregateRetirementRow.snapshot_id)))
        assert (
            tuple(
                db.scalars(
                    select(DailyUsageRollupRow.canonical_rollup).order_by(
                        DailyUsageRollupRow.snapshot_id
                    )
                )
            )
            == original
        )
    assert service.next_due_at() == due + timedelta(seconds=60)
    assert service.run_once()["state"] == "idle"
    clock["now"] += timedelta(seconds=60)
    assert service.run_once()["state"] == "ready"
    with schedules.sessions() as db:
        assert len(tuple(db.scalars(select(DailyAggregateRetirementRow.snapshot_id)))) == 1


def test_empty_daily_aggregate_migration_roundtrip(database_url):
    command.upgrade(Config("alembic.ini"), "0086")
    command.downgrade(Config("alembic.ini"), "0085")
    command.upgrade(Config("alembic.ini"), "0086")


def test_postgresql_concurrent_day_maintenance_skips_locked_progress(verified_week):
    if verified_week[0].sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL progress lock")
    schedules, _, _, _, service = ready(verified_week)
    assert service.discover() == 1
    with schedules.sessions.begin() as db:
        db.scalar(select(DailyAggregateWorkRow).with_for_update())
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(service.run_once).result(timeout=10)["state"] == "idle"
    assert service.run_once()["state"] == "ready"
    assert service.run_once()["state"] == "ready"
    with schedules.sessions() as db:
        assert len(tuple(db.scalars(select(DailyAggregateRetirementRow.snapshot_id)))) == 2
