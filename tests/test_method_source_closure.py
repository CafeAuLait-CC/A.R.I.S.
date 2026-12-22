"""A verified closure releases only a genuinely replaced consumer and cutover journal."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import monotonic
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, func, literal, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.daily_coverage import verify_daily_coverage
from aris.apps.composition.lyra_coverage import (
    CoverageBuildTarget,
    LyraCoverageRuntimeConfig,
    build_lyra_coverage_components,
)
from aris.apps.composition.verified_week_retention import retire_next_verified_week_batch
from aris.apps.composition.weekly_retention_workflow import WeeklyRetentionWorkflow
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.lyra.activity_preview_service import ActivityPreviewService
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.coverage_stream_models import CoverageStreamRow
from aris.modules.lyra.coverage_stream_schemas import AdvanceCoverageStream, CreateCoverageStream
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.method_closure_models import AccountingHandoffClosureRow
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.method_closure_service import AccountingSourceClosureService
from aris.modules.lyra.method_handoff import verified_method_predecessor
from aris.modules.lyra.models import UsageLedgerEntryRow, UsageTraceCursorRow
from aris.modules.lyra.reporting_gap_history_service import ReportingGapHistoryService
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.retention_service import trace_retention_boundaries_in_transaction
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeRequest
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.lyra.week_retention_work_schemas import RetentionStep, WeekRetentionRequest
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_schemas import UsageObservationQuery
from aris.modules.vega.usage_service import VegaUsageObservations
from tests.test_heartbeat import beat, heartbeat
from tests.test_retention_method_successor import CONTEXT as REPORT_CONTEXT
from tests.test_retention_method_successor import (
    accounting_successor,
    admin_state,
    derivations,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    verified_week,
)
from tests.test_trace_consumer import CONTEXT

__all__ = [
    "accounting_successor",
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "verified_week",
]
MAINTENANCE = BuildProofMaintenanceContext(request_id="fixture-accounting-source-seal")


def seal(f, **changes):
    values = {
        "before": f.following.end_at,
        "timezone": f.old.calendar.timezone,
        "now": f.schedules.clock(),
    }
    values.update(changes)
    return AccountingSourceClosureService(f.schedules.sessions).seal(
        MAINTENANCE, f.new.configuration, **values
    )


def old_records(f):
    return UsageTraceConsumerService(
        f.schedules.sessions,
        f.archive,
        VegaUsageObservations(f.schedules.sessions),
        configuration=f.old.configuration.trace,
        clock=f.schedules.clock,
    )


def partial_journal(f):
    cfg = f.old.configuration
    query = f.prefix.window.query.model_copy(
        update={"end_at": f.following.start_at + timedelta(days=1)}
    )
    graph = build_lyra_coverage_components(
        f.schedules.sessions,
        LyraCoverageRuntimeConfig(
            enabled=True, configuration=cfg, target=CoverageBuildTarget(id=uuid4(), query=query)
        ),
        clock=f.schedules.clock,
    )
    service = CoverageStreamService(CoverageFragmentService(graph.service.coverage))
    state = service.create(
        CONTEXT,
        CreateCoverageStream(
            id=uuid4(), query=query, expected_configuration_fingerprint=cfg.fingerprint
        ),
    )
    return service, state


def test_seal_keeps_real_position_and_idempotent_history_but_refuses_new_old_work(
    accounting_successor,
):
    f = accounting_successor
    records = old_records(f)
    command.downgrade(Config("alembic.ini"), "0104")
    command.upgrade(Config("alembic.ini"), "head")
    command.check(Config("alembic.ini"))
    before = records.position()
    original = records.exact(before.record_id)
    value = seal(f)
    assert value.position == before and value.successor == f.new.configuration
    assert value.superseded_stream is None
    assert seal(f) is None
    assert records.position() == before
    # The seal prevents new prefix writes but exact historical reads still work.
    from aris.modules.lyra.coverage_stream_schemas import StreamSourceCursor
    from aris.modules.lyra.source_prefix_boundary import capture_source_boundary_in_transaction
    from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository

    with f.schedules.sessions.begin() as db:
        config = f.old.configuration.trace
        original_prefix = SourcePrefixRepository(db).latest(config, before.revision)
        target = StreamSourceCursor.of(original_prefix.proofs[-1])
        assert (
            capture_source_boundary_in_transaction(db, config, target, f.schedules.clock())
            == original_prefix
        )
    assert records.consume(original.context, original.request).duplicate
    with pytest.raises(DomainError) as stopped:
        records.consume(
            CONTEXT,
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=before.configuration.fingerprint,
                expected_revision=before.revision,
                through_seq=before.after_seq,
            ),
        )
    assert stopped.value.code == "USAGE_SOURCE_SUPERSEDED"
    with f.schedules.sessions() as db:
        boundaries = trace_retention_boundaries_in_transaction(
            db, f.new.configuration.trace, f.following.end_at
        )
        old = next(b for b in boundaries if b.consumer_id == before.configuration.consumer_id)
        new = next(b for b in boundaries if b.consumer_id == f.new.configuration.trace.consumer_id)
        assert old.superseded_by == new.consumer_id and new.superseded_by is None
        assert old.processed_through_seq == before.after_seq
        assert db.scalar(select(func.count()).select_from(AccountingHandoffClosureRow)) == 1
        assert db.get(DomainEvent, str(value.event_id)).actor == MAINTENANCE.actor
    assert (
        f.schedules.verify_daily_week(
            REPORT_CONTEXT,
            f.old,
            f.week,
        )
        == f.old_report
    )


def test_successor_window_maintenance_protects_only_the_sealed_original_prefix(
    accounting_successor, monkeypatch
):
    from unittest.mock import Mock

    from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
    from aris.modules.lyra.window_retirement_service import WindowDetailMaintenance

    f = accounting_successor
    saved = f.prefix
    plan = TraceRetentionPlan(
        plan_id=f.new.id,
        definition_fingerprint=f.new.fingerprint,
        source=saved.window.source.query,
        timezone=f.new.calendar.timezone,
        trace=f.new.configuration.trace,
    )
    sessions = f.schedules.sessions

    def inspect(candidate):
        with sessions.begin() as db:
            return WindowDetailMaintenance._retire_one(
                db, Mock(), candidate, saved.request.id, 1, f.schedules.clock()
            )

    with pytest.raises(DomainError, match="different source calendar"):
        inspect(plan)
    assert seal(f) is not None
    assert inspect(plan) is None
    with sessions() as db:
        assert UsageWindowRepository(db).get(saved.request.id) == saved
    unrelated = plan.trace.model_copy(update={"consumer_id": "unrelated"})
    for other in (
        plan.model_copy(update={"trace": unrelated}),
        plan.model_copy(update={"timezone": "America/Phoenix"}),
    ):
        with pytest.raises(DomainError, match="different source calendar"):
            inspect(other)
    for changed in (
        saved.model_copy(update={"fingerprint": "0" * 64}),
        saved.model_copy(update={"request": saved.request.model_copy(update={"id": uuid4()})}),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(UsageWindowRepository, "get", lambda *args, changed=changed: changed)
            with pytest.raises(DomainError, match="different source calendar"):
                inspect(plan)


def test_exact_partial_journal_is_superseded_without_claiming_it_finished(accounting_successor):
    f = accounting_successor
    service, state = partial_journal(f)
    source = UsageArchiveHeadQuery(
        agent_id=f.old.configuration.trace.agent_id, node_id=f.old.configuration.trace.node_id
    )
    with f.schedules.sessions() as db:
        before = recording_source_requirements_in_transaction(db, source, deadline=monotonic() + 10)
    value = seal(f)
    assert value.superseded_stream == state
    assert value.superseded_stream.position.covered_until < state.plan.request.query.end_at
    assert service.exact(state.plan.request.id) == state
    assert service.create(CONTEXT, state.plan.request) == state
    with pytest.raises(DomainError) as stopped:
        service.advance(
            CONTEXT,
            AdvanceCoverageStream(
                id=uuid4(),
                stream_id=state.plan.request.id,
                expected_stream_fingerprint=state.plan.fingerprint,
                expected_revision=state.position.revision,
                expected_position_fingerprint=state.position.fingerprint,
            ),
        )
    assert stopped.value.code == "USAGE_SOURCE_SUPERSEDED"
    with f.schedules.sessions() as db:
        after = recording_source_requirements_in_transaction(db, source, deadline=monotonic() + 10)
    assert after.superseded_streams == 1 and before.superseded_streams == 0
    assert after.inspected_jobs == before.inspected_jobs
    assert (
        after.earliest_required_seq is None
        or after.earliest_required_seq > before.earliest_required_seq
    )


def test_missing_raw_requires_prior_exact_closure_and_changed_raw_still_refuses(
    accounting_successor, monkeypatch
):
    f = accounting_successor

    def check():
        with f.schedules.sessions() as db:
            return verified_method_predecessor(
                db,
                f.new.configuration,
                UsageLedgerRepository(db).head(f.old.configuration.trace.node_id),
                f.schedules.clock(),
                sessions=f.schedules.sessions,
            )

    with monkeypatch.context() as patch:
        patch.setattr(VegaUsageObservations, "observation_in_transaction", lambda *a: None)
        with pytest.raises(DomainError, match="missing without a closure"):
            check()
        with pytest.raises(DomainError):
            seal(f)
    value = seal(f)
    assert value is not None
    with monkeypatch.context() as patch:
        patch.setattr(VegaUsageObservations, "observation_in_transaction", lambda *a: None)
        assert check() == f.prefix
        original = UsageTraceRepository.position
        patch.setattr(
            UsageTraceRepository,
            "position",
            lambda repo, cfg: original(repo, cfg).model_copy(
                update={"after_seq": value.position.after_seq + 1}
            ),
        )
        with pytest.raises(DomainError, match="position changed"):
            check()


def test_wrong_calendar_open_week_and_multiple_unrelated_journals_do_not_close(
    accounting_successor,
):
    f = accounting_successor
    for changes in (
        {"now": f.following.end_at - timedelta(seconds=1)},
        {"before": f.following.end_at + timedelta(hours=1)},
        {"timezone": "America/Phoenix"},
    ):
        with pytest.raises(DomainError):
            seal(f, **changes)
    partial_journal(f)
    partial_journal(f)
    with pytest.raises(DomainError, match="one exact cutover journal"):
        seal(f)
    with f.schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AccountingHandoffClosureRow)) == 0


def test_native_concurrent_seal_is_once_and_frozen_rows_and_downgrade_are_guarded(
    accounting_successor,
):
    f = accounting_successor
    engine = f.schedules.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL source gates and immutable triggers")
    _, state = partial_journal(f)
    barrier = Barrier(2)

    def worker():
        barrier.wait()
        return seal(f)

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: worker(), range(2)))
    assert sum(r is not None for r in results) == 1
    value = next(r for r in results if r is not None)
    for statement in (
        update(AccountingHandoffClosureRow).values(fingerprint="0" * 64),
        update(UsageTraceCursorRow)
        .where(UsageTraceCursorRow.consumer_id == value.predecessor.trace.consumer_id)
        .values(after_seq=value.position.after_seq + 1),
        text("TRUNCATE usage_accounting_source_closures CASCADE"),
        update(CoverageStreamRow)
        .where(CoverageStreamRow.id == str(state.plan.request.id))
        .values(revision=state.position.revision + 1),
    ):
        with pytest.raises(DBAPIError), engine.begin() as db:
            db.execute(statement)
    with pytest.raises(RuntimeError, match="sealed accounting source prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0104")
    command.check(Config("alembic.ini"))
    table = UsageLedgerEntryRow.__table__
    columns = tuple(table.c)
    statement = table.insert().from_select(
        tuple(c.name for c in columns),
        select(
            *(
                literal(str(uuid4()))
                if c.name == "id"
                else literal(
                    value.successor.handoff.cutover.compute_observed_at + timedelta(seconds=1)
                )
                if c.name == "end_at"
                else c
                for c in columns
            )
        )
        .where(table.c.node_id == value.predecessor.trace.node_id)
        .limit(1),
    )
    with pytest.raises(DBAPIError, match="passes sealed cutover"), engine.begin() as db:
        db.execute(statement)


def test_startup_discovery_wakes_only_technical_waits_and_has_no_finished_or_early_sql(
    accounting_successor,
):
    f = accounting_successor
    s = f.schedules
    new_report = s.verify_daily_week(REPORT_CONTEXT, f.new, f.next_week)
    other_zone = f.new.model_copy(
        update={
            "calendar": f.new.calendar.model_copy(
                update={
                    "namespace": "fixture-additional-calendar",
                    "timezone": "America/Phoenix",
                }
            )
        }
    )
    plans = (f.old, other_zone, f.new)
    work = WeekRetentionWorkService(
        s.sessions, tuple(p.id for p in plans), enabled=True, clock=s.clock
    )
    for definition, week, report in (
        (f.old, f.week, f.old_report),
        (f.new, f.next_week, new_report),
    ):
        work.register(
            WeekRetentionRequest(
                plan_id=definition.id,
                definition_fingerprint=definition.fingerprint,
                source={
                    "agent_id": definition.configuration.trace.agent_id,
                    "node_id": definition.configuration.trace.node_id,
                },
                week=week,
                report_fingerprint=report.fingerprint,
            )
        )
    future = s.clock() + timedelta(days=7)

    def waiting(request):
        return RetentionStep(
            state="waiting",
            stage="payloads",
            reason="WAITING_DAY_LEDGER_REVIEW"
            if request.plan_id == f.old.id
            else "WAITING_SUCCESSOR_CHECKPOINT",
            next_due_at=future,
            detail={
                "blockers": ["selected_day_ledger_changed"]
                if request.plan_id == f.old.id
                else ["checkpoint_replay_anchor"]
            },
        )

    assert work.run_once(waiting).state == "waiting"
    assert work.run_once(waiting).state == "waiting"
    workflow = WeeklyRetentionWorkflow(s, work, plans)
    discovery = workflow.handoff_sources
    clock_before = f.clock["now"]
    f.clock["now"] = f.following.start_at
    engine = s.sessions.kw["bind"]

    def forbidden(*a, **kw):
        raise AssertionError("Finished or not-yet-due discovery queried SQL")

    event.listen(engine, "before_cursor_execute", forbidden)
    try:
        initial_due = discovery.next_due_at()
        assert initial_due > f.clock["now"] and not discovery.step()
        assert discovery.next_due_at() == initial_due
    finally:
        event.remove(engine, "before_cursor_execute", forbidden)
    f.clock["now"] = clock_before
    for _ in range(12):
        workflow.discover()
        if discovery.next_due_at() is None:
            break
    else:
        pytest.fail("Handoff source discovery did not finish")
    assert not discovery.attention
    with s.sessions() as db:
        closure = AccountingClosureRepository(db).for_successor(f.new.configuration.fingerprint)
        assert closure.before == f.following.end_at
    recent = work.recent()
    assert next(w for w in recent if w.request.plan_id == f.old.id).available_at == future
    assert next(w for w in recent if w.request.plan_id == f.new.id).available_at <= s.clock()
    event.listen(engine, "before_cursor_execute", forbidden)
    try:
        assert all(not discovery.step() for _ in range(20))
        assert discovery.next_due_at() is None
    finally:
        event.remove(engine, "before_cursor_execute", forbidden)


def test_native_seal_races_with_original_trace_and_journal_writers(
    accounting_successor,
    on_time_weekly_recording,
):
    f = accounting_successor
    engine = f.schedules.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL real producer and closure locks")
    records = old_records(f)
    before = records.position()
    service, state = partial_journal(f)
    head = f.archive.head(
        UsageArchiveHeadQuery(
            agent_id=f.new.configuration.trace.agent_id, node_id=f.new.configuration.trace.node_id
        )
    ).highest_committed_seq
    cutover = f.new.configuration.handoff.cutover
    client = on_time_weekly_recording[2][4]
    assert (
        beat(
            client,
            heartbeat(
                seq=head + 1,
                observed_at=(cutover.compute_observed_at + timedelta(seconds=30)).isoformat(),
                sent_at=datetime.now(UTC).isoformat(),
            ),
        ).status_code
        == 200
    )
    barrier = Barrier(4)

    def worker(kind):
        barrier.wait()
        try:
            if kind == "seal":
                return kind, seal(f)
            if kind == "trace":
                return kind, records.consume(
                    CONTEXT,
                    UsageTraceConsumeRequest(
                        id=uuid4(),
                        expected_configuration_fingerprint=before.configuration.fingerprint,
                        expected_revision=before.revision,
                        through_seq=head + 1,
                    ),
                )
            return kind, service.advance(
                CONTEXT,
                AdvanceCoverageStream(
                    id=uuid4(),
                    stream_id=state.plan.request.id,
                    expected_stream_fingerprint=state.plan.fingerprint,
                    expected_revision=state.position.revision,
                    expected_position_fingerprint=state.position.fingerprint,
                ),
            )
        except DomainError as error:
            assert error.code in {"USAGE_SOURCE_SUPERSEDED", "RETRYABLE_DATABASE_ERROR"}
            return kind, error.code

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(worker, ("seal", "trace", "journal", "seal")))
    with f.schedules.sessions() as db:
        value = AccountingClosureRepository(db).for_successor(f.new.configuration.fingerprint)
    if value is None:
        value = seal(f)
    assert value is not None, results
    assert value.position == records.position()
    assert value.superseded_stream == service.exact(state.plan.request.id)
    assert (
        value.superseded_stream.position.covered_until
        < value.superseded_stream.plan.request.query.end_at
    )
    with f.schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AccountingHandoffClosureRow)) == 1


@pytest.mark.parametrize("accounting_successor", ["later_idle"], indirect=True)
def test_original_week_retirement_can_pass_cutover_and_both_reports_survive_without_raw(
    accounting_successor,
    monkeypatch,
):
    f = accounting_successor
    s = f.schedules

    class RetentionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = s.clock() + timedelta(seconds=1)
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr("aris.modules.vega.payload_retirement_service.datetime", RetentionClock)
    for day in s.evidence_review(f.new, f.next_week).pending_days:
        verify_daily_coverage(s, f.new, day, record=True, transaction_timeout_ms=30000)
    new_report = s.verify_daily_week(REPORT_CONTEXT, f.new, f.next_week)
    maintenance = CompletedBuildMaintenance(s.sessions, clock=s.clock)
    with s.sessions() as db:
        needed = []
        for id in RetentionRepository(db).coverage_build_ids(
            f.old.configuration.trace.node_id, 128
        ):
            plan = CoverageBuildRepository(db).get(id)
            if plan.target_revision == plan.start_revision or BuildSealRepository(db).get(id):
                continue
            needed.append((id, UsageWindowRepository(db).get(plan.window_id).fingerprint))
    for id, fp in needed:
        maintenance.seal(
            MAINTENANCE,
            SealCompletedBuild(
                plan_id=id,
                expected_snapshot_fingerprint=fp,
                before=f.following.end_at,
                timezone=f.old.calendar.timezone,
            ),
        )
    assert seal(f) is not None
    source = UsageArchiveHeadQuery(
        agent_id=f.new.configuration.trace.agent_id, node_id=f.new.configuration.trace.node_id
    )
    history = ReportingGapHistoryService(
        ActivityPreviewService(s.sessions, f.archive), clock=s.clock
    )
    actor = ActorContext(
        actor_id=f.new.calendar.owner_id, request_id="fixture-method-closure-health"
    )
    for _ in range(8):
        if history.scan_next(actor, source, first_seq=1).state == "caught_up":
            break
    else:
        pytest.fail("Fixture health history did not catch up")
    cutover = f.new.configuration.handoff.cutover
    removed = 0
    outcomes = []
    for definition, week, report in (
        (f.old, f.week, f.old_report),
        (f.new, f.next_week, new_report),
    ):
        for _ in range(16):
            result = retire_next_verified_week_batch(
                s,
                definition,
                PayloadRetirementContext(request_id="fixture-method-closure-raw-exit"),
                week=week,
                expected_report_fingerprint=report.fingerprint,
                successor_definitions=(f.new,),
            )
            if result.state in {"complete", "waiting"}:
                outcomes.append(
                    (
                        str(week),
                        result.state,
                        result.preview.model_dump(
                            mode="json",
                            include={
                                "blockers",
                                "known_consumers",
                                "pending_work",
                                "payload_prefix",
                            },
                        ),
                    )
                )
                break
            assert result.state == "retired", result
            removed += result.receipt.retired_payloads
        else:
            pytest.fail("Bounded fixture raw retirement did not settle")
    assert removed > 0
    with s.sessions() as db:
        assert (
            VegaUsageObservations(s.sessions).observation_in_transaction(
                db,
                UsageObservationQuery(
                    agent_id=cutover.agent_id,
                    node_id=cutover.node_id,
                    message_id=cutover.message_id,
                    expected_seq=cutover.seq,
                ),
            )
            is None
        ), outcomes
        head = UsageLedgerRepository(db).head(source.node_id)
        assert (
            verified_method_predecessor(
                db, f.new.configuration, head, s.clock(), sessions=s.sessions
            )
            == f.prefix
        )
    assert s.verify_daily_week(REPORT_CONTEXT, f.old, f.week) == f.old_report
    assert s.verify_daily_week(REPORT_CONTEXT, f.new, f.next_week) == new_report
