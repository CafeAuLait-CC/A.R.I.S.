"""Actual producers, original closed-week authority and atomic leaf/Core retirement."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event, get_ident
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.coverage_day_retention import FRAGMENT, CoverageDayLogExpiry
from aris.core.contracts import DomainError
from aris.core.relay.schemas import EventSelector
from aris.modules.lyra.consolidated_day_service import ConsolidatedDayService
from aris.modules.lyra.coverage_day_retirement_models import CoverageDayRetirementRow
from aris.modules.lyra.coverage_day_retirement_repo import (
    CoverageDayRetirementRepository,
    lock_coverage_day_source,
)
from aris.modules.lyra.coverage_day_retirement_service import CoverageDayMaintenance
from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id
from aris.modules.lyra.coverage_stream_models import CoverageStreamStepRow
from aris.modules.lyra.coverage_stream_prefix import StreamSourcePrefixService
from aris.modules.lyra.coverage_stream_schemas import CreateCoverageStream
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.daily_rollup_models import DailyUsageRollupRow
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_schemas import AdvanceSourcePrefix
from aris.modules.lyra.trace_attestation_schemas import TraceAttestationRequest
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeRequest
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.vega import service as vega_service
from tests import test_verified_week_retirement as week_fixture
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
from tests.test_coverage_streams import incoming
from tests.test_resource_telemetry import put, resource_batch
from tests.test_trace_consumer import CONTEXT
from tests.test_weekly_coverage_schedule import finite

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


@pytest.fixture
def closed_day(request, monkeypatch):
    old_tick = week_fixture.run_tick
    captured = {}

    def with_stream(config, schedules, **kwargs):
        if not captured:
            many = getattr(request, "param", None) == "refresh65"
            boundary = getattr(request, "param", None) in {
                "boundary",
                "boundary_fixed",
                "boundary_before_closed",
            }
            steps = 31 if boundary else 80 if many else 32
            definition = config.plans[0]
            day = daily_coverage_targets(definition, definition.calendar.first_week)[0]
            graph = finite(schedules, definition, definition.calendar.first_week)
            coverage = graph.service.coverage
            streams = CoverageStreamService(CoverageFragmentService(coverage))
            state = streams.create(
                CONTEXT,
                CreateCoverageStream(
                    id=coverage_day_id(definition.configuration.fingerprint, day.query),
                    query=day.query,
                    expected_configuration_fingerprint=definition.configuration.fingerprint,
                ),
            )
            records, proofs = coverage.attestations.verifier, coverage.attestations
            base = records.position().revision
            assert base < 32
            existing_source = getattr(request, "param", None) == "existing_source"
            if existing_source:
                steps = base
            source_client = request.getfixturevalue("client")

            class ReceivedClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    at = schedules.clock()
                    return at.astimezone(tz) if tz else at.replace(tzinfo=None)

            def append_source(at):
                seq = records.position().after_seq + 1
                payload = resource_batch(seq=seq, observed_at=at)
                payload["resources"]["compute"].update(reported_processes=0, gpus=[])
                payload["sent_at"] = schedules.clock().isoformat()
                with monkeypatch.context() as patch:
                    patch.setattr(vega_service, "datetime", ReceivedClock)
                    response = put(source_client, payload)
                assert response.status_code == 200, response.json()
                receipt = records.consume(
                    CONTEXT,
                    UsageTraceConsumeRequest(
                        id=uuid4(),
                        expected_configuration_fingerprint=records.configuration.fingerprint,
                        expected_revision=records.position().revision,
                        through_seq=seq,
                        limit=1,
                    ),
                )
                record = records.exact(receipt.id)
                proofs.record(
                    CONTEXT,
                    TraceAttestationRequest(
                        id=uuid4(),
                        record_id=record.request.id,
                        expected_record_fingerprint=record.fingerprint,
                        source_cutoff=schedules.clock(),
                    ),
                )

            for revision in range(1, steps + 1):
                if revision > base:
                    origin = state.position.max_observed_at or day.query.start_at
                    at = origin + (day.query.end_at - origin) / (steps + 1 - revision)
                    append_source(at)
                advance = streams.advance(CONTEXT, incoming(state))
                assert advance.status == "advanced"
                state = advance.state
                if existing_source and state.position.covered_until == day.query.end_at:
                    steps = state.position.revision
                    break
            assert (
                state.position.covered_until == day.query.end_at
                and state.position.revision == steps
                and not state.position.requires_rebuild
            )
            prefix = StreamSourcePrefixService(streams)
            previous = None
            for _ in range((steps + 7) // 8 if existing_source else steps // 8):
                checkpoint = prefix.advance(
                    CONTEXT,
                    state.plan.request.id,
                    AdvanceSourcePrefix(
                        id=uuid4(),
                        expected_configuration_fingerprint=records.configuration.fingerprint,
                        previous=previous,
                        limit=8,
                    ),
                )
                previous = checkpoint.reference()
            assert previous.through_revision == (
                state.position.source.revision - 7 if boundary else state.position.source.revision
            )
            from aris.modules.lyra.coverage_build_schemas import AdmitCoverageWindow

            target = AdmitCoverageWindow(
                id=day.plan_id,
                query=day.query,
                expected_configuration_fingerprint=definition.configuration.fingerprint,
            )
            fixed = getattr(request, "param", None) in {"fixed", "boundary_fixed"}
            if fixed:
                from aris.modules.lyra.coverage_build_schemas import AdvanceCoverageBuildBatch
                from aris.modules.lyra.coverage_build_service import CoverageBuildService

                build = CoverageBuildService(coverage, graph.service.windows, clock=schedules.clock)
                plan = build.admit_current(CONTEXT, target)
                for revision in range(plan.start_revision, plan.target_revision, 8):
                    build.advance_batch(
                        CONTEXT,
                        AdvanceCoverageBuildBatch(
                            id=plan.request.id,
                            expected_plan_fingerprint=plan.fingerprint,
                            expected_revision=revision,
                            max_steps=8,
                        ),
                    )
                saved = build.finish(CONTEXT, plan.request.id)
                assert saved.snapshot.consolidation is None
            else:
                if getattr(request, "param", None) in {"refresh", "refresh65"}:
                    from aris.modules.lyra.ledger_repo import UsageLedgerRepository
                    from tests.test_ledger_window_reading import reverse

                    with schedules.sessions() as db:
                        repo = UsageLedgerRepository(db)
                        head = repo.head(day.query.node_id)
                        first = repo.revision(day.query.node_id, 1)
                    if many:
                        from aris.modules.lyra.current_period_repo import (
                            CurrentPeriodCoverageRepository,
                        )
                        from tests.test_ledger_segments import measurement

                        with schedules.sessions() as db:
                            fragments = CurrentPeriodCoverageRepository(db).fragments(state)
                        ranges = tuple(
                            f.fragment.query
                            for f in fragments
                            if f.fragment.query.end_at - f.fragment.query.start_at
                            >= timedelta(minutes=1)
                        )[-65:]
                        assert len(ranges) == 65
                        # Real refresh producers run over explicit synthetic
                        # original ledger history, as in the existing ledger tests.
                        for query in ranges:
                            _, head = measurement(
                                graph.service.windows,
                                first,
                                head,
                                schedules.clock(),
                                start=query.start_at + (query.end_at - query.start_at) / 4,
                            )
                    else:
                        reverse(graph.service.windows, first, head, schedules.clock())
                for _ in range(33):
                    direct = ConsolidatedDayService(graph.service.windows).capture(CONTEXT, target)
                    if direct.receipt is not None:
                        break
                assert direct.receipt is not None, direct
                if getattr(request, "param", None) in {"refresh", "refresh65"}:
                    assert direct.receipt.snapshot.consolidation.refreshes
                    captured["refreshes"] = direct.receipt.snapshot.consolidation.refreshes
            from aris.apps.composition.daily_coverage import daily_coverage_step

            for _ in range(8):
                saved = daily_coverage_step(
                    schedules.sessions,
                    definition,
                    definition.calendar.first_week,
                    clock=schedules.clock,
                    status_only=False,
                    prefix_proofs_per_tick=8,
                    transaction_timeout_ms=30000,
                )
                from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository

                with schedules.sessions() as db:
                    original = UsageWindowRepository(db).get(day.snapshot_id)
                if original is not None:
                    assert (original.consolidation is None) == fixed, saved
                    break
            else:
                pytest.fail("Original consolidated day did not save: " + str(saved))
            if boundary:
                from aris.modules.lyra.source_prefix_service import SourcePrefixService

                # Save the real day first, then verify a later original source.
                # Its eight-proof checkpoint contains, but ends beyond, the day.
                append_source(day.query.end_at + timedelta(seconds=30))
                covering = SourcePrefixService(
                    schedules.sessions,
                    proofs,
                    configuration=records.configuration,
                    clock=schedules.clock,
                ).advance(
                    CONTEXT,
                    AdvanceSourcePrefix(
                        id=uuid4(),
                        expected_configuration_fingerprint=records.configuration.fingerprint,
                        previous=previous,
                        limit=8,
                    ),
                )
                assert covering.reference().through_revision == state.position.source.revision + 1
                captured["covering_prefix"] = covering
            captured.update(
                streams=streams,
                state=state,
                day=day,
                consolidated=ConsolidatedDayService(graph.service.windows),
                fixed=fixed,
            )
        return old_tick(config, schedules, **kwargs)

    monkeypatch.setattr(week_fixture, "run_tick", with_stream)
    week = request.getfixturevalue("verified_week")
    if getattr(request, "param", None) in {"refresh", "refresh65", "existing_source"}:
        return week, captured
    schedules, definition, clock, closed = prepared_closed(week)
    assert closed.discover() == 1

    def maintenance():
        plan = TraceRetentionPlan(
            plan_id=definition.id,
            definition_fingerprint=definition.fingerprint,
            source={
                "agent_id": definition.configuration.trace.agent_id,
                "node_id": definition.configuration.trace.node_id,
            },
            timezone=definition.calendar.timezone,
            trace=definition.configuration.trace,
        )
        return CoverageDayMaintenance(
            schedules.sessions,
            (plan,),
            CoverageDayLogExpiry(),
            enabled=True,
            clock=lambda: schedules.clock() + timedelta(days=7),
        )

    if getattr(request, "param", None) in {"before_closed", "boundary_before_closed"}:
        return maintenance(), schedules, definition, captured, week
    errors = []

    def failure(context):
        errors.append((context.statement, str(context.original_exception)))

    event.listen(schedules.sessions.kw["bind"], "handle_error", failure)
    for _ in range(16):
        outcome = closed.step()
        assert outcome["state"] in {"ready", "completed"}, (outcome, errors)

        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Original closed source did not finish")
    event.remove(schedules.sessions.kw["bind"], "handle_error", failure)
    return maintenance(), schedules, definition, captured, week


@pytest.mark.parametrize("closed_day", ["before_closed", "boundary_before_closed"], indirect=True)
def test_same_week_closed_completion_rediscovers_a_previously_finished_scan(
    closed_day, settings, monkeypatch
):
    from aris.apps.ops.weekly_retention import WeeklyRetentionConfig, automatic_retention_runner

    owner, schedules, definition, data, _ = closed_day
    observed_at = owner.clock()
    scans = []
    candidates = owner.reader.candidates

    def scanned(*args):
        scans.append(1)
        return candidates(*args)

    monkeypatch.setattr(owner.reader, "candidates", scanned)
    for _ in range(8):
        assert owner.discover() == 0  # Genuine closed receipt does not exist yet.
        if not owner.discovery_more:
            break
    assert owner.finished
    with schedules.sessions() as db:
        assert CoverageDayRetirementRepository(db).row(data["state"].plan.request.id) is None
        if "covering_prefix" in data:
            from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository

            source = data["state"].position.source
            checkpoint = SourcePrefixRepository(db).latest(
                definition.configuration.trace, source.revision
            )
            assert checkpoint.reference().through_revision < source.revision
    runner = automatic_retention_runner(
        WeeklyRetentionConfig(
            enabled=True,
            database_url=settings.database_url,
            plans=(definition,),
            day_details_enabled=True,
            derivation_artifacts_enabled=True,
            ledger_operation_artifacts_enabled=True,
            ledger_entry_artifacts_enabled=True,
            daily_aggregate_artifacts_enabled=True,
            ledger_prefix_rows_enabled=True,
            coverage_day_details_enabled=True,
            max_steps_per_tick=1,
        ),
        schedules.sessions,
        clock=schedules.clock,
    )
    # Reuse the real saved-day owner and its unchanged retention-age clock.
    runner.workflow.coverage_days = owner
    for _ in range(16):
        result, _ = runner.drain()
        if result.get("discovered_coverage_days"):
            break
    else:
        pytest.fail("Same-week completed closure never invalidated the prior finished scan")
    assert result["discovered_coverage_days"] == 1
    assert owner.clock() == observed_at
    with schedules.sessions() as db:
        row = CoverageDayRetirementRepository(db).row(data["state"].plan.request.id)
        assert row is not None and row.state == "completed" and row.failures == 0
    # Finish the bounded discovery pass, then idle/completed historical receipts
    # must not trigger another scan on every drain or ordinary wake notification.
    for _ in range(8):
        if owner.finished:
            break
        owner.discover()
    assert owner.finished
    before = len(scans)
    runner.notify()
    result, _ = runner.drain()
    assert len(scans) == before and result["discovered_coverage_days"] == 0


@pytest.mark.parametrize("closed_day", ["boundary"], indirect=True)
def test_frozen_source_without_exact_prefix_keeps_day_and_advances_scan(closed_day, monkeypatch):
    from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
    from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository

    owner, schedules, definition, data, _ = closed_day
    state = data["state"]
    config = definition.configuration.trace
    revision = state.position.source.revision
    with schedules.sessions() as db:
        previous = SourcePrefixRepository(db).latest(config, revision)
        assert previous.reference().through_revision < revision
        assert SourcePrefixRepository(db).covering(config, revision) == data["covering_prefix"]
    seen = []

    def sealed(repo, consumer_id):
        seen.append(consumer_id)
        return object()

    monkeypatch.setattr(AccountingClosureRepository, "get", sealed)
    for _ in range(8):
        assert owner.discover() == 0
        if not owner.discovery_more:
            break
    assert owner.finished and config.consumer_id in seen
    assert owner.run_once()["state"] == "idle"
    with schedules.sessions() as db:
        assert SourcePrefixRepository(db).latest(config, revision) == previous
        assert CoverageDayRetirementRepository(db).row(state.plan.request.id) is None


@pytest.mark.parametrize("closed_day", ["boundary", "boundary_fixed"], indirect=True)
def test_real_closed_day_captures_exact_boundary_from_a_longer_verified_checkpoint(closed_day):
    from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository

    owner, schedules, definition, data, _ = closed_day
    state, covering = data["state"], data["covering_prefix"]
    target = state.position.source
    with schedules.sessions() as db:
        previous = SourcePrefixRepository(db).latest(
            definition.configuration.trace, target.revision
        )
        assert previous.reference().through_revision < target.revision
        assert (
            owner.reader.original(
                db, data["day"].snapshot_id, owner.plans, owner._before(), owner.clock()
            )
            is None
        )
    discovered = 0
    for _ in range(8):
        discovered += owner.discover()
        if not owner.discovery_more:
            break
    assert discovered == 1
    with schedules.sessions() as db:
        seal = CoverageDayRetirementRepository(db).seal(state.plan.request.id)
        boundary = SourcePrefixRepository(db).get(seal.source_prefix.id)
        assert boundary.reference().through_revision == target.revision
        assert boundary.max_observed_at == covering.max_observed_at
        assert boundary.proofs == covering.proofs[:-1]
    assert owner.run_once()["state"] == "completed"
    assert owner.run_once()["state"] == "idle"


@pytest.mark.parametrize("closed_day", ["consolidated", "fixed"], indirect=True)
def test_real_closed_day_full32_atomic_expiry_saved_reads_and_new_source(
    closed_day, record_property, monkeypatch, database_url
):
    owner, schedules, definition, data, week = closed_day
    streams, state = data["streams"], data["state"]
    if data["fixed"]:
        from aris.modules.lyra.build_seal_repo import BuildSealRepository
        from aris.modules.lyra.day_detail_repo import DayDetailRepository

        with schedules.sessions() as db:
            header = DayDetailRepository(db).provenance(data["day"].snapshot_id)
            assert owner.reader._saved_source(db, header, state, data["day"].plan_id)
            with monkeypatch.context() as patch:
                patch.setattr(BuildSealRepository, "for_snapshot", lambda *args: None)
                assert not owner.reader._saved_source(db, header, state, data["day"].plan_id)
            for changes in (
                {"identity_revision": header.identity_revision + 1},
                {"read_at": state.position.updated_at - timedelta(seconds=1)},
                {"ledger": header.ledger.model_copy(update={"revision": 0})},
                {"source": header.source.model_copy(update={"highest_committed_seq": 0})},
            ):
                assert not owner.reader._saved_source(
                    db, header.model_copy(update=changes), state, data["day"].plan_id
                )
            assert not owner.reader._saved_source(db, header, state, uuid4())
    with schedules.sessions() as db:
        before = {
            m.__tablename__: int(db.scalar(select(func.count()).select_from(m)))
            for m in (CoverageStreamStepRow, CoverageFragmentRow)
        }
        saved_ids = tuple(UUID(id) for id in db.scalars(select(DailyUsageRollupRow.snapshot_id)))
        saved_before = DailyUsageRollupRepository(db).get("node-a", saved_ids)
    discovered = 0
    for _ in range(8):
        discovered += owner.discover()
        if not owner.discovery_more:
            break
    assert discovered == 1
    assert owner.discover() == 0
    # BEFORE INSERT must reject a mixed source even when the declared position FP is unchanged.
    with schedules.sessions() as db:
        table = CoverageDayRetirementRow.__table__
        raw = dict(
            db.execute(select(*table.c).where(table.c.stream_id == str(state.plan.request.id)))
            .mappings()
            .one()
        )
    with pytest.raises(DBAPIError) as duplicate:
        with schedules.sessions.begin() as db:
            lock_coverage_day_source(db, state.plan.configuration.fingerprint, shared=False)
            db.execute(insert(table).values(**raw))
    assert getattr(duplicate.value.orig, "sqlstate", None) == "23505" or "UNIQUE constraint" in str(
        duplicate.value.orig
    )
    mixed = json.loads(raw["canonical_seal"])
    wrong = str(uuid4())
    mixed["state"]["position"]["source"]["id"] = wrong
    mixed["source_prefix"]["attestation_id"] = wrong
    raw["canonical_seal"] = json.dumps(mixed, sort_keys=True, separators=(",", ":"))
    with pytest.raises(DBAPIError) as invalid:
        with schedules.sessions.begin() as db:
            lock_coverage_day_source(db, state.plan.configuration.fingerprint, shared=False)
            db.execute(insert(table).values(**raw))
    assert (
        "coverage day retirement scope differs" in str(invalid.value.orig)
        and getattr(invalid.value.orig, "sqlstate", "23000") == "23000"
    )
    with schedules.sessions() as db:
        seal = CoverageDayRetirementRepository(db).seal(state.plan.request.id)
        assert seal and seal.state == state
        # A real unknown FK proves deletion and both Core phases roll back together.
        target = db.scalar(
            select(CoverageFragmentRow.id)
            .join(
                CoverageStreamStepRow, CoverageStreamStepRow.fragment_id == CoverageFragmentRow.id
            )
            .where(CoverageStreamStepRow.stream_id == str(state.plan.request.id))
        )
        original = streams.fragments.exact(UUID(target))
        core_target = str(original.event_id)
        db.execute(
            text(
                "CREATE TABLE fixture_day_ref(id varchar(36) PRIMARY KEY "
                "REFERENCES usage_coverage_fragments(id))"
            )
        )
        db.execute(text("INSERT INTO fixture_day_ref(id) VALUES(:id)"), {"id": target})
        db.commit()
    failed = owner.run_once()
    assert failed["retired"] == 0 and failed["state"] == "blocked", failed
    with schedules.sessions.begin() as db:
        assert CoverageDayRetirementRepository(db).remaining(state.plan.request.id) == 32
        db.execute(text("DROP TABLE fixture_day_ref"))
        db.execute(
            text(
                "CREATE TABLE fixture_core_day_ref(id varchar(36) PRIMARY KEY "
                "REFERENCES domain_events(event_id))"
            )
        )
        db.execute(text("INSERT INTO fixture_core_day_ref(id) VALUES(:id)"), {"id": core_target})
    # The genuine failure's finite deadline is respected, not reset or erased.
    retry_at = owner.clock() + timedelta(minutes=3)
    owner.clock = lambda: retry_at
    second = owner.run_once()
    assert second["retired"] == 0 and second["state"] == "blocked", second
    with schedules.sessions.begin() as db:
        assert CoverageDayRetirementRepository(db).remaining(state.plan.request.id) == 32
        db.execute(text("DROP TABLE fixture_core_day_ref"))
    retry_at += timedelta(minutes=3)
    # Registered consumers pin the whole page without consuming the genuine failure budget.
    expiry = owner.expire_logs
    old_subscribers = expiry.fragments.subscribers
    expiry.fragments.subscribers = lambda: (EventSelector(event_type=FRAGMENT, event_version=1),)
    pinned = owner.run_once()
    assert pinned["state"] == "blocked" and pinned["reason"] == "RETAINED_SOURCE_DEPENDENCY"
    expiry.fragments.subscribers = old_subscribers
    with schedules.sessions() as db:
        pending = CoverageDayRetirementRepository(db).row(state.plan.request.id)
        assert pending.after_revision == 0 and pending.failures == 2
        due = pending.available_at
    from aris.core.time import utc

    retry_at = utc(due)
    engine = schedules.sessions.kw["bind"]
    sql = []
    primary_thread = get_ident()
    held = Event()

    def latency(conn, cursor, statement, *args):
        if get_ident() == primary_thread:
            sql.append(statement)
        if engine.dialect.name == "postgresql" and get_ident() == primary_thread:
            sleep(0.1)

    def gate_held(conn, cursor, statement, *args):
        if get_ident() == primary_thread and statement.startswith("SELECT pg_advisory_xact_lock("):
            held.set()

    peer = CoverageDayMaintenance(
        schedules.sessions, owner.plans, CoverageDayLogExpiry(), enabled=True, clock=owner.clock
    )

    def other_owner():
        assert held.wait(5)
        return peer.run_once()

    event.listen(engine, "before_cursor_execute", latency)
    event.listen(engine, "after_cursor_execute", gate_held)
    began = monotonic()
    try:
        if engine.dialect.name == "postgresql":
            with ThreadPoolExecutor(max_workers=1) as pool:
                other = pool.submit(other_owner)
                result = owner.run_once()
                peer_result = other.result(timeout=5)
            assert (
                peer_result["state"] == "blocked"
                and peer_result["reason"] == "WAITING_COVERAGE_DAY_OWNER"
            ), peer_result
        else:
            result = owner.run_once()
    finally:
        elapsed = monotonic() - began
        event.remove(engine, "before_cursor_execute", latency)
        event.remove(engine, "after_cursor_execute", gate_held)
    assert result["state"] == "completed" and result["retired"] >= 32, result
    record_property("coverage_day_full32_sql", len(sql))
    record_property("coverage_day_full32_seconds", elapsed)
    if engine.dialect.name == "postgresql":
        assert elapsed < 10
    with schedules.sessions() as db:
        row = CoverageDayRetirementRepository(db).row(state.plan.request.id)
        assert (
            row.state == "completed"
            and row.failures == 2
            and row.canonical_batch is None
            and row.transient_guard is None
        )
        assert CoverageDayRetirementRepository(db).remaining(state.plan.request.id) == 0
        assert DailyUsageRollupRepository(db).get("node-a", saved_ids) == saved_before
        assert state.plan.request.id not in RetentionRepository(db).pending_coverage_stream_ids(
            "node-a", 65
        )
        assert (
            int(db.scalar(select(func.count()).select_from(CoverageStreamStepRow)))
            == before["usage_coverage_stream_steps"] - 32
        )
        assert (
            int(db.scalar(select(func.count()).select_from(CoverageFragmentRow)))
            == before["usage_coverage_fragments"] - row.retired_fragments
        )
    assert streams.exact(state.plan.request.id) == state
    for call in (
        lambda: streams.create(CONTEXT, state.plan.request),
        lambda: streams.advance(CONTEXT, incoming(state)),
    ):
        with pytest.raises(DomainError) as error:
            call()
        assert error.value.status == 410
    with pytest.raises(DomainError) as error:
        streams.fragments.exact(UUID(target))
    assert error.value.status == 404
    for request in (original.request, original.request.model_copy(update={"id": uuid4()})):
        with pytest.raises(DomainError) as error:
            streams.fragments.record(CONTEXT, request)
        assert error.value.status == 410
    from aris.modules.lyra.coverage_build_schemas import AdmitCoverageWindow

    target_day = AdmitCoverageWindow(
        id=data["day"].plan_id,
        query=data["day"].query,
        expected_configuration_fingerprint=state.plan.configuration.fingerprint,
    )

    def read_only(conn, cursor, statement, *args):
        assert not statement.startswith(("INSERT", "UPDATE", "DELETE"))
        assert "agent_messages" not in statement and "pg_advisory" not in statement

    event.listen(engine, "before_cursor_execute", read_only)
    try:
        if data["fixed"]:
            from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository

            with schedules.sessions() as db:
                saved = UsageWindowRepository(db).retained(data["day"].snapshot_id)
            assert saved.consolidated_source is None
        else:
            saved = data["consolidated"].saved_day(target_day)
            assert saved.consolidated_source.position_fingerprint == state.position.fingerprint
    finally:
        event.remove(engine, "before_cursor_execute", read_only)
    assert owner.run_once()["state"] == "idle"
    disabled = CoverageDayMaintenance(schedules.sessions, owner.plans, CoverageDayLogExpiry())
    assert (
        disabled.discover() == 0
        and disabled.next_due_at() is None
        and disabled.run_once()["state"] == "idle"
    )
    from aris.modules.lyra.ledger_repo import UsageLedgerRepository
    from tests.test_ledger_operation_retirement import append_future_sampling

    with schedules.sessions() as db:
        old_head = UsageLedgerRepository(db).head("node-a")
    head = append_future_sampling(schedules, definition, week[5], week[4], week[6], monkeypatch)
    assert head.revision > old_head.revision
    # Downgrading direct-source seals remains possible, but a real fixed-day
    # successor cannot be passed to the old, incompatible reader/SQL guard.
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    config = Config("alembic.ini")
    if data["fixed"]:
        with pytest.raises(RuntimeError, match="Fixed-day successor seals"):
            command.downgrade(config, "0097")
    else:
        command.downgrade(config, "0097")
        command.upgrade(config, "head")


def test_coverage_day_empty_migration_roundtrip_and_metadata(database_url, monkeypatch):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    command.check(config)
    command.downgrade(config, "0094")
    command.upgrade(config, "head")
    command.check(config)


@pytest.mark.parametrize("closed_day", ["refresh", "refresh65"], indirect=True)
def test_exact_report_refreshes_leave_with_day_detail_and_core_or_all_roll_back(
    closed_day, monkeypatch, database_url, record_property
):
    from sqlalchemy import delete

    from aris.apps.composition.day_refresh_retention import DayRefreshLogExpiry
    from aris.core.audit import AuditEntry
    from aris.core.events import DomainEvent, OutboxEntry
    from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
    from aris.modules.lyra.day_detail_repo import DayDetailRepository
    from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
    from tests.test_day_detail_retirement import prepare

    week, data = closed_day
    schedules, _, _, _, target, context, service, *_ = prepare(week)
    rows = data["refreshes"]
    ids = tuple(str(r.request.id) for r in rows)
    events = tuple(str(r.event_id) for r in rows)
    assert rows
    with schedules.sessions() as db:
        source = UsageWindowRepository(db).get(target.snapshot_id)
        original = DailyUsageRollupRepository(db).get("node-a", (target.snapshot_id,))
        assert CoverageFragmentRepository(db).get_many(tuple(r.request.id for r in rows))
        original_steps = int(db.scalar(select(func.count()).select_from(CoverageStreamStepRow)))

    def unchanged():
        with schedules.sessions() as db:
            assert UsageWindowRepository(db).get(target.snapshot_id) == source
            assert DayDetailRepository(db).completed(target.snapshot_id) is None
            assert CoverageFragmentRepository(db).get_many(tuple(r.request.id for r in rows)) == {
                r.request.id: r for r in rows
            }
            assert set(
                db.scalars(select(DomainEvent.event_id).where(DomainEvent.event_id.in_(events)))
            ) == set(events)

    # The typed service cannot quietly drop refresh/Core work when its owner
    # was not composed, and bare DELETE cannot use a date as authority.
    with pytest.raises(DomainError, match="not configured"):
        with schedules.sessions.begin() as db:
            service.retire_in_transaction(db, context, target)
    with pytest.raises(DBAPIError):
        with schedules.sessions.begin() as db:
            lock_coverage_day_source(db, source.window.configuration.fingerprint, shared=False)
            db.execute(delete(CoverageFragmentRow).where(CoverageFragmentRow.id.in_(ids)))
    unchanged()
    expiry = DayRefreshLogExpiry()
    service.expire_refreshes = expiry
    consumers = expiry.logs.subscribers
    expiry.logs.subscribers = lambda: (EventSelector(event_type=FRAGMENT, event_version=1),)
    with pytest.raises(DomainError, match="live consumers"):
        with schedules.sessions.begin() as db:
            service.retire_in_transaction(db, context, target)
    unchanged()
    expiry.logs.subscribers = consumers
    # An actual published Outbox row is also a real pin; restore only this
    # isolated test transaction's delivery marker with its savepoint.
    from sqlalchemy import update

    with schedules.sessions.begin() as db:
        point = db.begin_nested()
        db.execute(
            update(OutboxEntry)
            .where(OutboxEntry.event_id == events[0])
            .values(published_at=schedules.clock())
        )
        with pytest.raises(DomainError, match="live consumers"):
            service.retire_in_transaction(db, context, target)
        point.rollback()
    unchanged()
    for name, referenced, value in (
        ("fixture_refresh_domain_ref", "usage_coverage_fragments(id)", ids[0]),
        ("fixture_refresh_core_ref", "domain_events(event_id)", events[0]),
    ):
        with schedules.sessions.begin() as db:
            db.execute(
                text(f"CREATE TABLE {name}(id varchar(36) PRIMARY KEY REFERENCES {referenced})")
            )
            db.execute(text(f"INSERT INTO {name}(id) VALUES(:id)"), {"id": value})
        with pytest.raises(DBAPIError):
            with schedules.sessions.begin() as db:
                service.retire_in_transaction(db, context, target)
        unchanged()
        with schedules.sessions.begin() as db:
            db.execute(text(f"DROP TABLE {name}"))
    statements = []
    engine = schedules.sessions.kw["bind"]
    stale = schedules.sessions() if engine.dialect.name == "postgresql" else None
    if stale is not None:
        stale.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        table = CoverageFragmentRow.__table__
        old_row = dict(stale.execute(select(*table.c).where(table.c.id == ids[0])).mappings().one())
        assert stale.scalar(
            text("SELECT id FROM usage_window_snapshots WHERE id=:id"),
            {"id": str(target.snapshot_id)},
        ) == str(target.snapshot_id)

    def latency(conn, cursor, statement, *args):
        statements.append(statement)
        if engine.dialect.name == "postgresql" and len(rows) >= 65:
            sleep(0.1)

    event.listen(engine, "before_cursor_execute", latency)
    began = monotonic()
    try:
        with schedules.sessions.begin() as db:
            from aris.core.commands.budgets import transaction_budget

            transaction_budget(db, 1000, 3000, 30000)
            receipt = service.retire_in_transaction(db, context, target).receipt
    except BaseException:
        if stale is not None:
            stale.close()
        raise
    finally:
        elapsed = monotonic() - began
        event.remove(engine, "before_cursor_execute", latency)
    assert elapsed < 30
    record_property("embedded_refresh_count", len(rows))
    record_property("embedded_refresh_sql", len(statements))
    record_property("embedded_refresh_seconds", elapsed)
    if stale is not None:
        try:
            old_row["id"] = str(uuid4())
            with pytest.raises(DBAPIError) as conflict:
                stale.execute(insert(table).values(**old_row))
            assert getattr(conflict.value.orig, "sqlstate", None) == "40001"
        finally:
            stale.close()
    with schedules.sessions() as db:
        assert DayDetailRepository(db).completed(target.snapshot_id) == receipt
        assert DailyUsageRollupRepository(db).get("node-a", (target.snapshot_id,)) == original
        header = DayDetailRepository(db).provenance(target.snapshot_id)
        assert header.consolidated_source.evidence_fingerprint == source.consolidation.fingerprint
        assert CoverageFragmentRepository(db).get_many(tuple(r.request.id for r in rows)) == {}
        assert (
            int(db.scalar(select(func.count()).select_from(CoverageStreamStepRow)))
            == original_steps
        )
        for model in (DomainEvent, OutboxEntry):
            assert not tuple(db.scalars(select(model.event_id).where(model.event_id.in_(events))))
        assert not tuple(db.scalars(select(AuditEntry.id).where(AuditEntry.target.in_(ids))))
        assert db.get(DomainEvent, str(data["state"].plan.event_id)) is not None
        assert db.scalar(
            select(AuditEntry.changes).where(AuditEntry.action == "lyra.day_detail.retired")
        )["retired_refreshes"] == len(rows)
    with schedules.sessions.begin() as db:
        assert service.retire_in_transaction(db, context, target).duplicate
    for request in (rows[0].request, rows[0].request.model_copy(update={"id": uuid4()})):
        with pytest.raises(DomainError) as expired:
            data["streams"].fragments.record(CONTEXT, request)
        assert expired.value.status == 410
    with pytest.raises(DomainError) as missing:
        data["streams"].fragments.exact(rows[0].request.id)
    assert missing.value.status == 404
    # Database insertion must independently forbid recreating the old exact
    # body even before separate stream-leaf maintenance creates its own seal.
    with pytest.raises(DBAPIError):
        with schedules.sessions.begin() as db:
            CoverageFragmentRepository(db).append(rows[0])
            db.flush()
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    with pytest.raises(RuntimeError, match="Retired embedded refreshes"):
        command.downgrade(Config("alembic.ini"), "0098")
