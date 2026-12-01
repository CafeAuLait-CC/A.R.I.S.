"""Historical windows keep original daily totals while interval detail expires atomically."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_repo import checked_build_seal
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_rollup import roll_up_saved_coverage
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.window_provenance import capture_window_provenance
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_retirement_repo import WindowDetailRetirementRepository
from aris.modules.lyra.window_retirement_service import WindowDetailMaintenance
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from tests.test_segment_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    original_rows,
    partition_recording,
    source_weekly_recording,
    verified_week,
)
from tests.test_segment_retirement import ready as segment_ready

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


def ready(state):
    schedules, definition, incoming, _, clock, segments, *_ = segment_ready(state)
    service = WindowDetailMaintenance(schedules.sessions, segments, enabled=True)
    assert service.discover() == 0
    for _ in range(8):
        if segments.run_once()["state"] == "completed":
            break
    else:
        pytest.fail("Fixture segment maintenance did not finish")
    assert service.discover() == 1 and service.discover() == 0
    with schedules.sessions() as db:
        ids = (
            tuple(
                db.scalars(
                    select(UsageWindowSnapshotRow.id).where(
                        UsageWindowSnapshotRow.end_at - UsageWindowSnapshotRow.start_at
                        > timedelta(days=6)
                    )
                )
            )
            if db.get_bind().dialect.name == "postgresql"
            else tuple(
                row.id
                for row in db.scalars(select(UsageWindowSnapshotRow))
                if row.end_at - row.start_at > timedelta(days=6)
            )
        )
        assert len(ids) in {1, 2}
        originals = tuple(UsageWindowRepository(db).get(UUID(id)) for id in sorted(ids))
    return schedules, definition, incoming, clock, service, originals


@pytest.mark.parametrize(
    "verified_week", [{"legacy_window": True, "legacy_windows": 2}], indirect=True
)
def test_legacy_window_expiry_preserves_original_summary_and_seal_and_is_atomic(
    verified_week, monkeypatch
):
    schedules, definition, incoming, _, service, originals = ready(verified_week)
    original = originals[0]
    reader = UsageWindowReader(schedules.sessions)
    from aris.core.commands.schemas import ActorContext

    actor = ActorContext(actor_id=definition.calendar.owner_id, request_id="legacy-window-reader")
    expected = roll_up_saved_coverage(reader.read(actor, original.request.id), "day")
    before = original_rows(schedules.sessions)
    report = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    engine = schedules.sessions.kw["bind"]
    database_errors = []
    if engine.dialect.name == "postgresql":
        entered, release = Event(), Event()

        def observe_failure(context):
            database_errors.append(str(context.original_exception).splitlines()[0])

        def pause(connection, cursor, statement, *args):
            if (
                statement.lower().startswith("insert into usage_window_detail_retirements")
                and not entered.is_set()
            ):
                entered.set()
                assert release.wait(5)

        event.listen(engine, "before_cursor_execute", pause)
        event.listen(engine, "handle_error", observe_failure)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                saving = pool.submit(service.run_once)
                try:
                    assert entered.wait(5), saving.result(timeout=1)
                    assert (
                        reader.read(actor, original.request.id).snapshot_fingerprint
                        == original.fingerprint
                    )
                    assert pool.submit(service.run_once).result(timeout=3)["state"] == "idle"
                finally:
                    release.set()
                result = saving.result(timeout=5)
        finally:
            release.set()
            event.remove(engine, "before_cursor_execute", pause)
            event.remove(engine, "handle_error", observe_failure)
    else:
        result = service.run_once()
    assert result["retired"] == len(originals) == 2, (result, database_errors)
    assert service.run_once()["state"] == "completed"
    assert service.next_due_at() is None and service.run_once()["state"] == "idle"
    with schedules.sessions() as db:
        kept = WindowDetailRetirementRepository(db).get(original.request.id)
        assert kept.provenance == capture_window_provenance(original)
        assert (
            DailyUsageRollupRepository(db).get("node-a", (original.request.id,))[
                original.request.id
            ]
            == expected
        )
        header = UsageWindowRepository(db).retained(original.request.id)
        plan = CoverageBuildRepository(db).get(kept.build_plan_id)
        assert checked_build_seal(db, plan, header).fingerprint == kept.build_seal_fingerprint
        from aris.modules.lyra.trace_consumer_schemas import canonical_trace
        from aris.modules.lyra.window_retirement_schemas import window_tombstone

        first_saving = (
            kept.provenance.original_canonical_bytes
            - len(canonical_trace(kept).encode())
            - len(window_tombstone(kept).encode())
            - len(canonical_trace(expected).encode())
        )
        second = WindowDetailRetirementRepository(db).get(originals[1].request.id)
        second_summary = DailyUsageRollupRepository(db).get("node-a", (originals[1].request.id,))[
            originals[1].request.id
        ]
        assert second.provenance == capture_window_provenance(originals[1])
        assert result["removed_bytes"] == first_saving + (
            second.provenance.original_canonical_bytes
            - len(canonical_trace(second).encode())
            - len(window_tombstone(second).encode())
            - len(canonical_trace(second_summary).encode())
        )
    with pytest.raises(DomainError) as expired:
        reader.read(actor, original.request.id)
    assert expired.value.status == 410
    assert original_rows(schedules.sessions) == before
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == report
    for sql in (
        "UPDATE usage_window_snapshots SET canonical_snapshot=canonical_snapshot",
        "DELETE FROM usage_window_detail_retirements",
        "UPDATE usage_window_detail_retirements SET fingerprint=fingerprint",
        "UPDATE usage_window_detail_retirement_work SET retired_count=retired_count",
    ):
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(text(sql))
    if engine.dialect.name == "postgresql":
        with pytest.raises(DBAPIError), schedules.sessions.begin() as db:
            db.execute(text("TRUNCATE usage_window_detail_retirements CASCADE"))
    with monkeypatch.context() as patch:
        patch.setattr(WindowDetailRetirementRepository, "get", lambda *args: None)
        with pytest.raises(DomainError) as broken:
            reader.read(actor, original.request.id)
        assert broken.value.status == 503
    with pytest.raises(RuntimeError, match="Expired historical window bodies"):
        command.downgrade(Config("alembic.ini"), "0079")


@pytest.mark.parametrize("verified_week", [{"legacy_window": True}], indirect=True)
def test_legacy_window_rejects_rehashed_wrong_origin_rolls_back_and_has_finite_retry(
    verified_week, monkeypatch
):
    schedules, _, _, clock, service, originals = ready(verified_week)
    original = originals[0]
    changed = capture_window_provenance(original).model_copy(update={"event_id": uuid4()})
    changed = changed.model_copy(update={"fingerprint": changed.content_fingerprint()})
    with monkeypatch.context() as patch:
        patch.setattr(
            "aris.modules.lyra.window_retirement_service.capture_window_provenance",
            lambda *args: changed,
        )
        result = service.run_once()
        assert result["state"] == "failed" and result["retired"] == 0
    status = service.recent()[0]
    service.retry(UUID(status["work_id"]), datetime.fromisoformat(status["updated_at"]))
    append = WindowDetailRetirementRepository.append

    def interrupted(repo, value):
        append(repo, value)
        raise DomainError("RETRYABLE_DATABASE_ERROR", "Synthetic interrupted commit", 503)

    with monkeypatch.context() as patch:
        patch.setattr(WindowDetailRetirementRepository, "append", interrupted)
        for failures in range(1, 4):
            result = service.run_once()
            assert result["retired"] == 0 and result["state"] == (
                "waiting" if failures < 3 else "failed"
            ), result
            with schedules.sessions() as db:
                assert UsageWindowRepository(db).get(original.request.id) == original
                assert not DailyUsageRollupRepository(db).get("node-a", (original.request.id,))
            due = service.next_due_at()
            if failures < 3:
                assert due == service._now() + timedelta(seconds=60 * 2 ** (failures - 1))
                clock["now"] = due
            else:
                assert due is None
    assert service.failed_count() == 1 and service.run_once()["state"] == "idle"
    status = service.recent()[0]
    stamp = datetime.fromisoformat(status["updated_at"])
    with pytest.raises(DomainError) as stale:
        service.retry(UUID(status["work_id"]), stamp - timedelta(seconds=1))
    assert stale.value.status == 409
    service.retry(UUID(status["work_id"]), stamp)
    assert service.run_once()["retired"] == 1
    assert service.run_once()["state"] == "completed" and service.next_due_at() is None
