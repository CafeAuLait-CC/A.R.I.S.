from datetime import UTC, datetime, time, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import RolePermission
from aris.core.contracts import DomainError
from aris.modules.lyra.daily_rollup_models import DailyUsageRollupRow
from aris.modules.lyra.weekly_from_daily import (
    DailyWindowReference,
    WeeklyFromDailyQuery,
    WeeklyFromDailyReader,
)
from tests.test_saved_usage_ui import (
    CONTEXT,
    admin_state,
    closed,
    counts,
    coverage,
    derivations,
    history_state,
    incoming_window,
    ledger,
    saved_ui,
    windows,
)

__all__ = [
    "admin_state",
    "closed",
    "coverage",
    "derivations",
    "history_state",
    "ledger",
    "saved_ui",
    "windows",
]


def test_week_builds_from_saved_local_days_without_source_messages(saved_ui, monkeypatch):
    state, _, _, actor, _, ids = saved_ui
    original = incoming_window(state)
    first_day = original.query.start_at.date()
    week = first_day - timedelta(days=first_day.weekday())
    dates = [week + timedelta(days=i) for i in range(7)]
    first = datetime.combine(week, time.min, UTC)
    captured_at = max(state.service._now(), first + timedelta(days=8))
    monkeypatch.setattr(state.service, "clock", lambda: captured_at)
    monkeypatch.setattr(state.service.identities, "clock", lambda: captured_at)
    query = WeeklyFromDailyQuery(node_id="node-a", week=week, timezone="UTC")
    reader = WeeklyFromDailyReader(state.service.reader)
    references = []
    proofs = []
    day_queries = []
    daily = []
    for date in dates:
        start = datetime.combine(date, time.min, UTC)
        window = original.query.model_copy(
            update={"start_at": start, "end_at": start + timedelta(days=1)}
        )
        request = original.model_copy(update={"id": uuid4(), "query": window})
        snapshot = state.service.capture(CONTEXT, request).snapshot
        reference = DailyWindowReference(
            snapshot_id=request.id, snapshot_fingerprint=snapshot.fingerprint
        )
        daily.append(reader.save_day(actor, window, reference))
        references.append(reference)
        day_queries.append(window)
        proofs.append(snapshot.window)

    def only_consolidated(conn, cursor, sql, *args):
        assert "agent_messages" not in sql.lower()
        assert "usage_window_snapshots" not in sql.lower()

    with pytest.raises(DBAPIError), state.service.sessions.begin() as db:
        db.execute(
            update(DailyUsageRollupRow)
            .where(DailyUsageRollupRow.snapshot_id == str(references[0].snapshot_id))
            .values(canonical_rollup="{}")
        )
    before = counts(state.service)
    engine = state.service.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", only_consolidated)
    try:
        reader = WeeklyFromDailyReader(state.service.reader)
        assert reader.save_day(actor, day_queries[0], references[0]) == daily[0]
        full = reader.read(actor, query, tuple(references))
        reversed_order = reader.read(actor, query, tuple(reversed(references)))
        assert full == reversed_order
        assert full.missing_days == () and full.coverage == "partial"
        assert full.recorded_microseconds == sum(day.recorded_microseconds for day in proofs) > 0
        assert full.verified_usage_microseconds == sum(
            day.verified_usage_microseconds for day in proofs
        )
        assert full.total_usage_microseconds is None
        assert sum(row.microseconds for row in full.durations) == 7 * 86400 * 1000000
        missing = reader.read(actor, query, tuple(references[:-1]))
        assert missing.missing_days == (dates[-1],) and missing.total_usage_microseconds is None
        with pytest.raises(DomainError) as mismatch:
            reader.read(
                actor, query, (references[0].model_copy(update={"snapshot_fingerprint": "0" * 64}),)
            )
        assert mismatch.value.code == "CONFLICT"
        with state.service.sessions.begin() as db:
            db.execute(delete(RolePermission).where(RolePermission.permission_id == ids["all"]))
        with pytest.raises(DomainError) as denied:
            reader.read(actor, query, tuple(references))
        assert denied.value.code == "PERMISSION_DENIED"
    finally:
        event.remove(engine, "before_cursor_execute", only_consolidated)
    assert counts(state.service) == before


def test_report_storage_distinguishes_saved_summary_missing_detail_and_missing_day(saved_ui):
    from aris.modules.lyra.coverage_rollup import SavedCoverageRollup
    from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
    from aris.modules.lyra.report_storage import (
        DailyReportStorageService,
        DailyStorageQuery,
        DailyStorageReference,
    )

    state, _, _, actor, _, ids = saved_ui
    original = incoming_window(state)
    start = datetime.combine(original.query.start_at.date(), time.min, UTC)
    window = original.query.model_copy(
        update={"start_at": start, "end_at": start + timedelta(days=1)}
    )
    request = original.model_copy(update={"id": uuid4(), "query": window})
    snapshot = state.service.capture(CONTEXT, request).snapshot
    saved = WeeklyFromDailyReader(state.service.reader).save_day(
        actor,
        window,
        DailyWindowReference(snapshot_id=request.id, snapshot_fingerprint=snapshot.fingerprint),
    )
    retained = saved.model_copy(update={"snapshot_id": uuid4()})
    retained = SavedCoverageRollup.model_validate(
        {**retained.model_dump(mode="json"), "fingerprint": retained.content_fingerprint()}
    )
    with state.service.sessions.begin() as db:
        # A retained summary deliberately has no interval row, as after future compaction.
        # No deletion or immutable-table guard is bypassed for this fixture.
        DailyUsageRollupRepository(db).insert(retained)
    missing = uuid4()
    service = DailyReportStorageService(state.service.sessions)
    query = DailyStorageQuery(
        node_id="node-a",
        mode="node",
        days=(
            DailyStorageReference(
                snapshot_id=saved.snapshot_id,
                expected_snapshot_fingerprint=saved.snapshot_fingerprint,
                expected_rollup_fingerprint=saved.fingerprint,
            ),
            DailyStorageReference(
                snapshot_id=retained.snapshot_id,
                expected_snapshot_fingerprint=retained.snapshot_fingerprint,
                expected_rollup_fingerprint=retained.fingerprint,
            ),
            DailyStorageReference(snapshot_id=missing),
        ),
    )
    engine = state.service.sessions.kw["bind"]
    metadata = []

    def metadata_only(conn, cursor, sql, *args):
        statement = sql.lower()
        assert not any(
            table in statement
            for table in (
                "agent_messages",
                "usage_ledger_entries",
                "canonical_rollup",
                "canonical_snapshot",
            )
        )
        if "usage_daily_rollups" in statement or "usage_window_snapshots" in statement:
            metadata.append(statement)

    event.listen(engine, "before_cursor_execute", metadata_only)
    try:
        with state.service.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            values = service.read_in_transaction(db, actor, query)
        assert len(metadata) == 2
        assert (
            values[saved.snapshot_id].daily_summary_available
            and values[saved.snapshot_id].intervals_available
        )
        assert (
            values[retained.snapshot_id].daily_summary_available
            and not values[retained.snapshot_id].intervals_available
        )
        assert (
            not values[missing].daily_summary_available and not values[missing].intervals_available
        )
        invalid = query.model_copy(
            update={
                "days": (
                    query.days[0].model_copy(update={"expected_rollup_fingerprint": "0" * 64}),
                )
            }
        )
        with state.service.sessions() as db, pytest.raises(DomainError) as mismatch:
            service.read_in_transaction(db, actor, invalid)
        assert mismatch.value.code == "CONFLICT"
        with state.service.sessions.begin() as db:
            db.execute(delete(RolePermission).where(RolePermission.permission_id == ids["all"]))
        with state.service.sessions() as db:
            assert (
                service.read_in_transaction(db, actor, query.model_copy(update={"mode": "mine"}))
                == values
            )
        with state.service.sessions() as db, pytest.raises(DomainError) as denied:
            service.read_in_transaction(db, actor, query)
        assert denied.value.status == 403
    finally:
        event.remove(engine, "before_cursor_execute", metadata_only)
