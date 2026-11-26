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
        from aris.modules.lyra.day_provenance import DaySnapshotProvenance, capture_day_provenance
        from aris.modules.lyra.trace_consumer_schemas import canonical_trace

        header = capture_day_provenance(snapshot)
        assert header.snapshot_fingerprint == snapshot.fingerprint
        assert header.query == snapshot.window.query and header.source == snapshot.window.source
        assert (
            header.ledger == snapshot.window.ledger
            and header.prefix_checkpoint == snapshot.window.prefix_checkpoint
        )
        assert header.interval_cells == len(snapshot.window.cells)
        assert not header.interval_details_available and not header.deletion_enabled
        assert header.original_canonical_bytes == len(canonical_trace(snapshot).encode())
        assert len(canonical_trace(header).encode()) < header.original_canonical_bytes
        assert "cells" not in header.model_dump() and "manifests" not in header.model_dump()
        assert DaySnapshotProvenance.model_validate_json(header.model_dump_json()) == header
        with pytest.raises(ValueError):
            capture_day_provenance(snapshot.model_copy(update={"fingerprint": "f" * 64}))
        with pytest.raises(ValueError):
            DaySnapshotProvenance.model_validate(
                {**header.model_dump(), "interval_cells": header.interval_cells + 1}
            )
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


def test_retained_daily_summary_reads_and_exports_without_intervals_or_ledger(
    saved_ui, monkeypatch
):
    import csv
    import io
    from uuid import UUID

    from aris.core.access.models import Role, RoleBinding
    from aris.core.commands.schemas import ActorContext
    from aris.interfaces.usage.daily_summary_report import daily_summary_csv, daily_summary_html
    from aris.modules.lyra.coverage_rollup import SavedCoverageRollup
    from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
    from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader
    from aris.modules.lyra.window_reader import UsageWindowReader
    from tests.test_saved_usage_ui import HEADERS

    state, client, surface, actor, other, ids = saved_ui
    original = incoming_window(state)
    start = datetime.combine(original.query.start_at.date(), time.min, UTC)
    at = max(state.service._now(), start + timedelta(days=2))
    monkeypatch.setattr(state.service, "clock", lambda: at)
    monkeypatch.setattr(state.service.identities, "clock", lambda: at)
    window = original.query.model_copy(
        update={"start_at": start, "end_at": start + timedelta(days=1)}
    )
    request = original.model_copy(update={"id": uuid4(), "query": window})
    captured = state.service.capture(CONTEXT, request).snapshot
    saved = WeeklyFromDailyReader(state.service.reader).save_day(
        actor,
        window,
        DailyWindowReference(snapshot_id=request.id, snapshot_fingerprint=captured.fingerprint),
    )
    retained = saved.model_copy(update={"snapshot_id": uuid4()})
    retained = SavedCoverageRollup.model_validate(
        {**retained.model_dump(mode="json"), "fingerprint": retained.content_fingerprint()}
    )
    with state.service.sessions.begin() as db:
        DailyUsageRollupRepository(db).insert(retained)
        role = Role(id=str(uuid4()), name="fixture-own-day-summary")
        db.add(role)
        db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=ids["own"]))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(other),
                role_id=role.id,
                scope_type="node",
                scope_id="node-a",
            )
        )
    windows = UsageWindowReader(
        state.service.sessions, personal_node_projection=True, clock=lambda: at
    )
    reader = SavedDailySummaryReader(windows)
    surface.daily_summaries = reader
    query = {
        "source": "daily_summary",
        "node_id": "node-a",
        "mode": "node",
        "id": str(retained.snapshot_id),
    }
    engine = state.service.sessions.kw["bind"]

    def no_originals(conn, cursor, sql, *args):
        assert not any(
            table in sql.lower()
            for table in ("agent_messages", "usage_ledger_entries", "usage_window_snapshots")
        )

    event.listen(engine, "before_cursor_execute", no_originals)
    try:
        with state.service.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            node = reader.read_in_transaction(
                db, actor, retained.snapshot_id, node_id="node-a", mode="node"
            )
            own = reader.read_in_transaction(
                db, actor, retained.snapshot_id, node_id="node-a", mode="mine"
            )
            empty = reader.read_in_transaction(
                db,
                ActorContext(actor_id=UUID(str(other)), request_id="own-day"),
                retained.snapshot_id,
                node_id="node-a",
                mode="mine",
            )
        assert (
            node.verified_usage_microseconds > 0
            and own.verified_usage_microseconds == node.verified_usage_microseconds
        )
        assert own.query.owner_id == actor.actor_id and all(
            row.owner_id == actor.actor_id for row in own.durations
        )
        assert empty.verified_usage_microseconds == 0 and empty.total_usage_microseconds is None
        assert str(actor.actor_id) not in empty.model_dump_json()
        assert all(row.state == "recorded" for row in node.durations)
        assert not node.quota_usage_available and node.session_evidence_state == "not_assessed"
        html = daily_summary_html(own, {str(actor.actor_id): "<script>own</script>"}, {})
        assert b"<script>" not in html and b"&lt;script&gt;" in html
        csv_body = daily_summary_csv(own, {str(actor.actor_id): "=formula"}, {})
        rows = list(csv.DictReader(io.StringIO(csv_body.decode("utf-8-sig"))))
        assert all(None not in row and None not in row.values() for row in rows)
        assert rows[1]["display_name"] == "'=formula"
        assert (
            sum(int(row["usage_microseconds"]) for row in rows[1:])
            == own.verified_usage_microseconds
        )
        for accept in ("application/json", "text/html", "text/csv"):
            response = client.post(
                "/internal/usage/snapshots/read",
                headers={**HEADERS, "Accept": accept},
                json={**query, "mode": "mine"},
            )
            assert response.status_code == 200, response.text
            assert str(other) not in response.text
            assert response.headers["cache-control"] == "no-store"
        assert (
            client.post(
                "/internal/usage/snapshots/read",
                headers=HEADERS,
                json={**query, "owner_id": str(other)},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/internal/usage/snapshots/read", headers=HEADERS, json={**query, "grain": "day"}
            ).status_code
            == 422
        )
        with state.service.sessions.begin() as db:
            db.execute(delete(RolePermission).where(RolePermission.permission_id == ids["all"]))
        assert (
            client.post("/internal/usage/snapshots/read", headers=HEADERS, json=query).status_code
            == 403
        )
        assert (
            client.post(
                "/internal/usage/snapshots/read", headers=HEADERS, json={**query, "mode": "mine"}
            ).status_code
            == 200
        )
    finally:
        event.remove(engine, "before_cursor_execute", no_originals)
