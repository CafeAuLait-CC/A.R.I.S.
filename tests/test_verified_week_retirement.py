import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.daily_coverage import daily_coverage_step, verify_daily_coverage
from aris.apps.composition.verified_week_retention import (
    RetireVerifiedWeek,
    prepare_verified_week_batch,
    retire_verified_week_batch,
)
from aris.apps.composition.weekly_retention import preview_week_retention
from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig, main
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.activity_preview_service import ActivityPreviewService
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.ledger_schemas import UsagePostingContext
from aris.modules.lyra.reporting_gap_history_service import ReportingGapHistoryService
from aris.modules.lyra.retention_capture_service import (
    protect_pending_recording_in_transaction,
    require_pending_source_in_transaction,
)
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_schemas import AdvanceSourcePrefix
from aris.modules.lyra.source_prefix_service import SourcePrefixService
from aris.modules.lyra.trace_attestation_schemas import TraceAttestationRequest
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConsumeContext,
    UsageTraceConsumeRequest,
)
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.vega import service as vega_service
from aris.modules.vega.models import AgentArchiveState
from aris.modules.vega.payload_retirement_schemas import (
    PayloadRetirementContext,
    PayloadRetirementRequest,
)
from aris.modules.vega.payload_retirement_service import VegaPayloadMaintenance
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery, UsageArchiveQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from tests.test_administration import NOW
from tests.test_heartbeat import beat, heartbeat
from tests.test_historical_usage_facts import owner, ownership
from tests.test_resource_telemetry import put, resource_batch
from tests.test_weekly_coverage_schedule import (
    CONTEXT,
    admin_state,
    derivations,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    run_tick,
    setup,
)

__all__ = [
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "on_time_weekly_recording",
]


@pytest.fixture
def verified_week(on_time_weekly_recording, settings, monkeypatch, request):
    state = on_time_weekly_recording
    option = getattr(request, "param", 0)
    options = option if isinstance(option, dict) else {"extra": option}
    seed_received = NOW + timedelta(seconds=options.get("seed_received_seconds", 180))

    class SeedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = seed_received
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    # The shared recording fixture starts at seq 3. Supply its explicitly excluded
    # two historical heartbeats through ingress, preserving receipt-time ordering.
    with monkeypatch.context() as patch:
        patch.setattr(vega_service, "datetime", SeedClock)
        for seq in (1, 2):
            observed = (NOW - timedelta(seconds=60 - 15 * seq)).isoformat()
            response = beat(
                state[2][4],
                heartbeat(
                    seq=seq,
                    observed_at=observed,
                    sent_at=seed_received.isoformat(),
                ),
            )
            assert response.status_code == 200, response.json()
    schedules, config, legacy, clock, graph = setup(state, settings)
    extra = options.get("extra", 0)
    interleaved = options.get("interleaved", False)
    edge = weekly_report_period(legacy.calendar, legacy.calendar.first_week).end_at
    if interleaved:
        assert extra == 0
        extra = 3
        seed_received = edge + timedelta(seconds=30)
    if extra:
        source = UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a")
        last = VegaUsageArchive(schedules.sessions).head(source).highest_committed_seq
        with monkeypatch.context() as patch:
            patch.setattr(vega_service, "datetime", SeedClock)
            for offset in range(extra):
                response = beat(
                    state[2][4],
                    heartbeat(
                        seq=last + 1 + offset,
                        observed_at=(
                            (edge + timedelta(seconds=(-30, 15, -15)[offset]))
                            if interleaved
                            else NOW + timedelta(seconds=170, microseconds=offset)
                        ).isoformat(),
                        sent_at=seed_received.isoformat(),
                    ),
                )
                assert response.status_code == 200, response.json()
            # Heartbeats alone do not move the last compute replay anchor.
            idle = resource_batch(
                seq=last + extra + 1,
                observed_at=(edge + timedelta(seconds=30))
                if interleaved
                else NOW + timedelta(seconds=options.get("idle_seconds", 175)),
            )
            idle["resources"]["compute"].update(reported_processes=0, gpus=[])
            idle["sent_at"] = seed_received.isoformat()
            response = put(state[2][4], idle)
            assert response.status_code == 200, response.json()
            extra += 1
        records, proofs = state[0].evidence.records, state[0].evidence.attestations
        for _ in range(extra // 128 + 3):
            if records.position().after_seq >= last + extra:
                break
            receipt = records.consume(
                UsageTraceConsumeContext(request_id="fixture-added-heartbeats"),
                UsageTraceConsumeRequest(
                    id=uuid4(),
                    expected_configuration_fingerprint=records.configuration.fingerprint,
                    expected_revision=records.position().revision,
                    through_seq=last + extra,
                    limit=128,
                ),
            )
            stored = records.exact(receipt.id)
            proofs.record(
                UsageTraceConsumeContext(request_id="fixture-added-heartbeat-proof"),
                TraceAttestationRequest(
                    id=uuid4(),
                    record_id=receipt.id,
                    expected_record_fingerprint=stored.fingerprint,
                    source_cutoff=schedules.clock(),
                ),
            )
        else:
            pytest.fail("Fixture original consumer did not catch up")
        for _ in range(max(32, extra // 4 + 8)):
            assert not graph.run_once()["failures"]
    definition = CoverageScheduleDefinition.model_validate(
        {
            **legacy.model_dump(mode="json"),
            "daily_rollups": True,
            "session_occupancy": options.get("session_occupancy", legacy.session_occupancy),
        }
    )
    if options.get("legacy_window", False):
        from aris.apps.composition.lyra_coverage import build_lyra_coverage_components
        from tests.test_weekly_coverage_schedule import drain, finite

        drain(schedules, config)
        for _ in range(options.get("legacy_windows", 1) - 1):
            template = finite(schedules, legacy, legacy.calendar.first_week).configuration
            additional = build_lyra_coverage_components(
                schedules.sessions,
                template.model_copy(
                    update={"target": template.target.model_copy(update={"id": uuid4()})}
                ),
                clock=schedules.clock,
            )
            for _ in range(16):
                if additional.run_once()["state"] == "finished":
                    break
            else:
                pytest.fail("Additional legacy window did not finish")
    config = config.model_copy(
        update={
            "plans": (definition,),
            "prefix_proofs_per_tick": options.get(
                "prefix_proofs_per_tick", config.prefix_proofs_per_tick
            ),
        }
    )
    for _ in range(options.get("weekly_ticks", 64)):
        result = run_tick(config, schedules, clock=schedules.clock)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Weekly fixture did not complete: " + str(result))
    week = definition.calendar.first_week
    period = weekly_report_period(definition.calendar, week)
    if options.get("verify", True):
        for day in schedules.evidence_review(definition, week).pending_days:
            verify_daily_coverage(
                schedules, definition, day, record=True, transaction_timeout_ms=30000
            )
    # Complete the separate original consumer's exclusion checkpoint as well.
    for records, proofs in [(state[0].evidence.records, state[0].evidence.attestations)]:
        service = SourcePrefixService(
            schedules.sessions, proofs, configuration=records.configuration, clock=schedules.clock
        )
        for _ in range(32):
            progress = service.status(records.configuration, period.end_at)
            if (
                progress.latest is not None
                and progress.latest.through_revision == progress.source_revision
            ):
                break
            service.advance(
                UsageTraceConsumeContext(request_id="fixture-retirement-prefix"),
                AdvanceSourcePrefix(
                    id=uuid4(),
                    expected_configuration_fingerprint=records.configuration.fingerprint,
                    previous=progress.latest,
                    limit=1 if interleaved else options.get("source_prefix_limit", 8),
                ),
            )
    maintenance = CompletedBuildMaintenance(schedules.sessions, clock=schedules.clock)
    with schedules.sessions() as db:
        ids = RetentionRepository(db).coverage_build_ids("node-a", 128)
        snapshots = []
        for id in ids:
            plan = CoverageBuildRepository(db).get(id)
            saved = UsageWindowRepository(db).get(plan.window_id)
            if plan.target_revision > plan.start_revision:
                snapshots.append((id, saved.fingerprint))
    for id, fingerprint in snapshots if options.get("seal", True) else ():
        maintenance.seal(
            BuildProofMaintenanceContext(request_id="fixture-retirement-seal"),
            SealCompletedBuild(
                plan_id=id,
                expected_snapshot_fingerprint=fingerprint,
                before=period.end_at,
                timezone="UTC",
            ),
        )
    if options.get("legacy_window", False):
        for id, fingerprint in snapshots:
            with schedules.sessions() as db:
                plan = CoverageBuildRepository(db).get(id)
            if plan.request.query.end_at - plan.request.query.start_at < timedelta(days=6):
                continue
            request = SealCompletedBuild(
                plan_id=id,
                expected_snapshot_fingerprint=fingerprint,
                before=period.end_at,
                timezone="UTC",
            )
            for _ in range(8):
                status = maintenance.inspect(request)
                if status.next_batch is None:
                    break
                maintenance.retire(
                    BuildProofMaintenanceContext(request_id="fixture-legacy-window-proof-exit"),
                    status.next_batch,
                )
            else:
                pytest.fail("Legacy window fixture did not finish its original proof exit")
    source = UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a")
    archive = VegaUsageArchive(schedules.sessions, clock=schedules.clock)
    actor = ActorContext(
        actor_id=definition.calendar.owner_id, request_id="fixture-retirement-health"
    )
    history = ReportingGapHistoryService(
        ActivityPreviewService(schedules.sessions, archive), clock=schedules.clock
    )
    for _ in range(options.get("health_scan_ticks", 4)):
        if history.scan_next(actor, source, first_seq=1).state == "caught_up":
            break
    else:
        pytest.fail("Fixture health scan did not catch up")
    preview = preview_week_retention(schedules, definition, week)
    if options.get("verify", True) and options.get("seal", True):
        assert (
            preview.payload_prefix is not None and preview.payload_prefix.first_seq is not None
        ), preview
    first_seq = preview.payload_prefix.first_seq if preview.payload_prefix else None
    through_seq = preview.payload_prefix.through_seq if preview.payload_prefix else None
    first_seq = first_seq or 1
    through_seq = through_seq or first_seq + 7
    with schedules.sessions() as db:
        reports = archive.reporting_page_in_transaction(
            db,
            UsageArchiveQuery(
                **source.model_dump(),
                after_seq=first_seq - 1,
                through_seq=min(through_seq, first_seq + 7),
            ),
        ).reports
    batch = PayloadRetirementRequest(
        id=uuid4(),
        source=source,
        before=preview.payload_received_before or period.end_at,
        dependency_fingerprint=preview.maintenance_dependency_fingerprint,
        reports=reports,
    )
    incoming = RetireVerifiedWeek(
        week=week, expected_report_fingerprint=preview.reviewed.report_fingerprint, batch=batch
    )
    return schedules, definition, incoming, archive, graph, clock, state[2][4], state[1]


def test_consumer_without_checkpoint_protects_only_its_replay_input(
    verified_week, on_time_weekly_recording
):
    from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService

    schedules, definition, incoming, *_ = verified_week
    records = on_time_weekly_recording[0].evidence.records
    start = incoming.batch.reports[1].seq
    assert start < incoming.batch.reports[-1].seq
    config = records.configuration.model_copy(
        update={"consumer_id": "later-consumer", "initial_after_seq": start}
    )
    later = UsageTraceConsumerService(
        schedules.sessions,
        records.archive,
        records.observations,
        configuration=config,
        clock=schedules.clock,
    )
    later.consume(
        UsageTraceConsumeContext(request_id="fixture-later-consumer"),
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=config.fingerprint,
            expected_revision=0,
            through_seq=start + 1,
            limit=1,
        ),
    )
    preview = preview_week_retention(schedules, definition, incoming.week)
    (boundary,) = (
        item for item in preview.known_consumers if item.consumer_id == config.consumer_id
    )
    assert boundary.checkpoint_through_seq is None
    assert "week_overlaps_required_source" in preview.blockers
    assert (preview.payload_prefix.first_seq, preview.payload_prefix.through_seq) == (
        incoming.batch.reports[0].seq,
        start,
    )


@pytest.mark.parametrize(
    "verified_week,split_calendar",
    [(0, False), ({"interleaved": True}, False), (0, True)],
    indirect=["verified_week"],
)
def test_verified_week_exit_preserves_saved_report_and_replays_the_same_batch(
    verified_week, settings, tmp_path, capsys, on_time_weekly_recording, monkeypatch, split_calendar
):
    schedules, definition, incoming, archive, graph, clock, client, _ = verified_week
    from aris.modules.vega import payload_retirement_service

    class MaintenanceClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = clock["now"]
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    # Keep the simulated closed-week clock consistent with its fixed read cutoff.
    clock["now"] += timedelta(seconds=1)
    monkeypatch.setattr(payload_retirement_service, "datetime", MaintenanceClock)
    original = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    ctx = PayloadRetirementContext(request_id="fixture-verified-week-retire")
    result = retire_verified_week_batch(schedules, definition, ctx, incoming)
    assert result.retired_payloads == len(incoming.batch.reports) > 2 and not result.duplicate
    assert incoming.batch.reports[-1].seq > definition.configuration.trace.initial_after_seq
    assert retire_verified_week_batch(schedules, definition, ctx, incoming).duplicate
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == original
    config = WeeklyCoverageConfig(
        enabled=True, environment="test", database_url=settings.database_url, plans=(definition,)
    )
    config_path, request_path = tmp_path / "runtime.json", tmp_path / "reviewed-batch.json"
    config_path.write_text(
        json.dumps(
            {
                **config.model_dump(mode="json"),
                "database_url": settings.database_url,
            }
        )
    )
    request_path.write_text(incoming.model_dump_json())
    for path in (config_path, request_path):
        path.chmod(0o600)
    assert main(["--config", str(config_path), "--retire-batch", str(request_path)]) == 0
    assert json.loads(capsys.readouterr().out)["duplicate"] is True
    head = archive.head(incoming.batch.source)
    start = weekly_report_period(definition.calendar, incoming.week).end_at + timedelta(hours=1)
    for offset in range(4):
        payload = ownership(
            resource_batch(
                seq=head.highest_committed_seq + 1 + offset,
                observed_at=start + timedelta(seconds=15 * offset),
            ),
            [owner(username="linux-user")],
        )
        payload["sent_at"] = datetime.now(UTC).isoformat()
        response = put(client, payload)
        assert response.status_code == 200, response.json()
    response = beat(
        client,
        heartbeat(
            seq=head.highest_committed_seq + 5,
            observed_at=(start + timedelta(seconds=60)).isoformat(),
            sent_at=datetime.now(UTC).isoformat(),
        ),
    )
    assert response.status_code == 200, response.json()
    clock["now"] = max(clock["now"], datetime.now(UTC)) + timedelta(seconds=1)
    for _ in range(8):
        assert not graph.run_once()["failures"]
    assert schedules.evidence_review(definition, incoming.week).pending_days == ()
    next_week = incoming.week + timedelta(days=7)
    following_definition = definition
    if split_calendar:
        following_definition = CoverageScheduleDefinition.model_validate(
            {
                **definition.model_dump(mode="json"),
                "calendar": {
                    **definition.calendar.model_dump(mode="json"),
                    "namespace": definition.calendar.namespace + "-current",
                    "first_week": next_week,
                },
            }
        )
        config = config.model_copy(update={"plans": (following_definition,)})
    alternatives = (following_definition,) if split_calendar else ()
    for _ in range(64):
        day = daily_coverage_step(
            schedules.sessions,
            following_definition,
            next_week,
            clock=schedules.clock,
            status_only=False,
            prefix_proofs_per_tick=8,
            transaction_timeout_ms=30000,
            include_weekly=False,
        )
        if day["state"] == "day_saved":
            break
    else:
        pytest.fail("Next reporting day did not finish after the original payloads expired")
    clock["now"] = max(
        clock["now"], weekly_report_period(definition.calendar, next_week).scheduled_for
    ) + timedelta(minutes=1)
    for _ in range(128):
        successor = run_tick(config, schedules, clock=schedules.clock)
        assert not successor["needs_attention"], successor
        if successor["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Next weekly report did not finish after the original payloads expired")
    later = schedules.verify_daily_week(CONTEXT, following_definition, next_week)
    assert later.week == next_week and len(later.report.days) == 7
    before_checks = preview_week_retention(
        schedules, definition, incoming.week, successor_definitions=alternatives
    )
    assert before_checks.successor_report_fingerprint is None
    for day in schedules.evidence_review(following_definition, next_week).pending_days:
        verify_daily_coverage(
            schedules, following_definition, day, record=True, transaction_timeout_ms=30000
        )
    if split_calendar:
        assert (
            preview_week_retention(
                schedules, definition, incoming.week
            ).successor_report_fingerprint
            is None
        )
        wrong_source = following_definition.model_copy(
            update={
                "configuration": following_definition.configuration.model_copy(
                    update={"gpu_uuids": ("GPU-other",)}
                )
            }
        )
        assert (
            preview_week_retention(
                schedules, definition, incoming.week, successor_definitions=(wrong_source,)
            ).successor_report_fingerprint
            is None
        )
    after_checks = preview_week_retention(
        schedules, definition, incoming.week, successor_definitions=alternatives
    )
    assert after_checks.successor_report_fingerprint == later.fingerprint
    assert after_checks.replay_protected_before_at > before_checks.replay_protected_before_at
    assert after_checks.payload_received_before >= after_checks.end_at
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == original

    # The fixture also has an independent original consumer. Advance it to the
    # successor source before asserting that every consumer releases the old week.
    report_clock = clock["now"]
    evidence = on_time_weekly_recording[0].evidence
    records, proofs = evidence.records, evidence.attestations
    consumed = records.consume(
        UsageTraceConsumeContext(request_id="fixture-successor-original-consumer"),
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=records.configuration.fingerprint,
            expected_revision=records.position().revision,
            through_seq=archive.head(incoming.batch.source).highest_committed_seq,
            limit=128,
        ),
    )
    proofs.record(
        UsageTraceConsumeContext(request_id="fixture-successor-original-proof"),
        TraceAttestationRequest(
            id=uuid4(),
            record_id=consumed.id,
            expected_record_fingerprint=records.exact(consumed.id).fingerprint,
            source_cutoff=report_clock,
        ),
    )
    prefix = SourcePrefixService(
        schedules.sessions, proofs, configuration=records.configuration, clock=schedules.clock
    )
    for _ in range(8):
        progress = prefix.status(records.configuration, later.report.end_at)
        if (
            progress.latest is not None
            and progress.latest.through_revision == progress.source_revision
        ):
            break
        prefix.advance(
            UsageTraceConsumeContext(request_id="fixture-successor-original-prefix"),
            AdvanceSourcePrefix(
                id=uuid4(),
                expected_configuration_fingerprint=records.configuration.fingerprint,
                previous=progress.latest,
                limit=8,
            ),
        )
    clock["now"] = report_clock
    if incoming.batch.before > original.report.end_at:
        # The later week's leading packet must itself reach its retention boundary.
        clock["now"] = max(clock["now"], later.report.end_at + timedelta(days=7, minutes=6))

    from aris.apps.composition.weekly_retention_workflow import WeeklyRetentionWorkflow
    from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
    from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService

    plans = (definition, following_definition) if split_calendar else (definition,)
    work = WeekRetentionWorkService(
        schedules.sessions, tuple(plan.id for plan in plans), enabled=True, clock=schedules.clock
    )
    workflow = WeeklyRetentionWorkflow(schedules, work, plans, day_details_enabled=True)
    assert workflow.discover()[0] == 2
    retired_days = 0
    for _ in range(96):
        claim = work.claim()
        if claim is None:
            due = work.next_due_at()
            assert due is not None and due <= clock["now"] + timedelta(minutes=5)
            clock["now"] = due
            claim = work.claim()
        assert claim is not None, [
            (item.request.week, item.state, item.stage, item.reason, item.detail)
            for item in work.recent()
        ]
        outcome = workflow(claim.request)
        if outcome.detail.get("action") == "retired_day_detail":
            # Replay the committed deletion before persisting its cursor, as after a crash.
            replay = workflow(claim.request)
            assert replay.detail["retired_day_details"] == 0
            assert replay.detail["detail_day_index"] == outcome.detail["detail_day_index"]
            retired_days += outcome.detail["retired_day_details"]
        assert work.finish(claim, outcome)
        if claim.request.week == incoming.week and outcome.state == "completed":
            break
    else:
        preview = preview_week_retention(schedules, definition, incoming.week)
        pytest.fail(
            "Expired week source and detail maintenance did not finish: "
            + str(preview.pending_work)
            + " / "
            + str(preview.observations)
            + " / "
            + str(preview.payload_prefix)
            + " / "
            + str(preview.known_consumers)
            + " / "
            + str(outcome)
        )
    assert retired_days == 7
    with schedules.sessions() as db:
        assert len(db.scalars(select(DayDetailRetirementRow.snapshot_id)).all()) == 7
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == original
    assert schedules.verify_daily_week(CONTEXT, following_definition, next_week) == later
    # Another source preview must continue using the compact headers, not expired bodies.
    final = preview_week_retention(schedules, definition, incoming.week)
    assert final.observations.messages == 0 and not (
        set(final.blockers)
        - {
            "pending_recording_or_retained_build_source",
            "week_overlaps_required_source",
            "checkpoint_replay_anchor",
            "active_trace_or_open_run",
            "unprocessed_packets",
            "reporting_history_not_scanned",
        }
    )


def test_verified_week_refuses_a_different_report_or_a_batch_outside_its_binding(verified_week):
    schedules, definition, incoming, *_ = verified_week
    ctx = PayloadRetirementContext(request_id="fixture-verified-week-refusal")
    for changed in (
        incoming.model_copy(update={"expected_report_fingerprint": "0" * 64}),
        incoming.model_copy(
            update={"batch": incoming.batch.model_copy(update={"dependency_fingerprint": "0" * 64})}
        ),
    ):
        with pytest.raises(DomainError) as denied:
            retire_verified_week_batch(schedules, definition, ctx, changed)
        assert denied.value.code == "CONFLICT"


def test_a_new_pending_recording_protects_its_sources_after_week_verification(verified_week):
    schedules, definition, incoming, archive, graph, *_, original = verified_week
    incoming = prepare_verified_week_batch(schedules, definition, incoming.week)
    request = original.model_copy(update={"id": uuid4()})
    graph.pump.jobs.enqueue(UsagePostingContext(request_id="fixture-late-queue"), request)
    before = preview_week_retention(schedules, definition, incoming.week)
    assert before.pending_work.inspected_jobs == 1
    assert before.pending_work.earliest_required_seq <= incoming.batch.reports[-1].seq
    with pytest.raises(DomainError) as protected:
        retire_verified_week_batch(
            schedules,
            definition,
            PayloadRetirementContext(request_id="fixture-pending-refusal"),
            incoming,
        )
    assert protected.value.code == "CONFLICT"
    with schedules.sessions() as db:
        assert (
            archive.reporting_page_in_transaction(
                db,
                UsageArchiveQuery(
                    **incoming.batch.source.model_dump(),
                    after_seq=incoming.batch.reports[0].seq - 1,
                    through_seq=incoming.batch.reports[-1].seq,
                ),
            ).reports
            == incoming.batch.reports
        )


def test_week_retirement_rollback_keeps_originals_and_has_no_success_receipt(
    verified_week, monkeypatch
):
    schedules, definition, incoming, archive, *_ = verified_week
    context = PayloadRetirementContext(request_id="fixture-week-rollback")
    original = VegaPayloadMaintenance.retire_in_transaction

    def interrupted(self, db, ctx, batch):
        original(self, db, ctx, batch)
        raise RuntimeError("fixture week retirement interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(VegaPayloadMaintenance, "retire_in_transaction", interrupted)
        with pytest.raises(RuntimeError, match="retirement interrupted"):
            retire_verified_week_batch(schedules, definition, context, incoming)
    with schedules.sessions() as db:
        assert (
            VegaPayloadMaintenance(schedules.sessions).completed_in_transaction(
                db, context, incoming.batch
            )
            is None
        )
        assert (
            archive.reporting_page_in_transaction(
                db,
                UsageArchiveQuery(
                    **incoming.batch.source.model_dump(),
                    after_seq=incoming.batch.reports[0].seq - 1,
                    through_seq=incoming.batch.reports[-1].seq,
                ),
            ).reports
            == incoming.batch.reports
        )
    assert not retire_verified_week_batch(schedules, definition, context, incoming).duplicate


def test_postgresql_retirement_serializes_registration_replay_and_stale_capture(verified_week):
    schedules, definition, incoming, *_ = verified_week
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL registration gate and RR serialization")
    context = PayloadRetirementContext(request_id="fixture-week-parallel")

    def retire():
        return retire_verified_week_batch(schedules, definition, context, incoming)

    with schedules.sessions.begin() as register, ThreadPoolExecutor(max_workers=1) as pool:
        protect_pending_recording_in_transaction(register)
        with pytest.raises(DomainError) as busy:
            pool.submit(retire).result(timeout=5)
        assert busy.value.code == "RETRYABLE_DATABASE_ERROR"
    stale = schedules.sessions()
    try:
        stale.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        assert stale.scalar(select(AgentArchiveState.retired_through_seq)) == 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: retire(), range(2)))
        assert sorted(value.duplicate for value in results) == [False, True]
        with pytest.raises(DBAPIError) as changed:
            require_pending_source_in_transaction(stale, incoming.batch.source, 3)
        assert changed.value.orig.sqlstate == "40001"
    finally:
        stale.rollback()
        stale.close()


def retention_state(archive, source):
    with archive.sessions() as db:
        return archive.retention_state_in_transaction(db, source)


def test_postgresql_automatic_retirement_yields_to_a_source_reader_without_aborting_it(
    verified_week,
):
    from aris.apps.composition.verified_week_retention import retire_next_verified_week_batch
    from aris.modules.vega.archive_guard_service import (
        ArchiveSourceBusy,
        protect_archive_sources_in_transaction,
        try_lock_archive_retirement_in_transaction,
    )

    schedules, definition, incoming, archive, *_ = verified_week
    if schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL shared source locks")
    source = incoming.batch.source
    with schedules.sessions() as reader:
        protect_archive_sources_in_transaction(reader, source)
        with pytest.raises(ArchiveSourceBusy):
            retire_next_verified_week_batch(
                schedules,
                definition,
                PayloadRetirementContext(request_id="fixture-background-yield"),
                week=incoming.week,
                expected_report_fingerprint=incoming.expected_report_fingerprint,
            )
        # SKIP LOCKED did not time out or poison the foreground transaction.
        assert reader.scalar(text("SELECT 1")) == 1
        assert archive.retention_state_in_transaction(reader, source).retired_through_seq == 0
    result = retire_next_verified_week_batch(
        schedules,
        definition,
        PayloadRetirementContext(request_id="fixture-background-resume"),
        week=incoming.week,
        expected_report_fingerprint=incoming.expected_report_fingerprint,
        max_batches=4,
    )
    assert result.state == "retired" and result.receipt.retired_payloads > 0
    assert len(result.receipts) == 1  # Exclusive sources retain their original flank budget.
    from aris.modules.vega.receipt_compaction_service import VegaReceiptMaintenance

    receipts = VegaReceiptMaintenance(schedules.sessions)
    pending = receipts.prepare(source, uuid4())
    assert pending is not None
    context = PayloadRetirementContext(request_id="fixture-compaction-yield")
    with schedules.sessions() as reader:
        protect_archive_sources_in_transaction(reader, source)
        with pytest.raises(ArchiveSourceBusy):
            receipts.compact(context, pending, wait_for_source=False)
        assert reader.scalar(text("SELECT 1")) == 1
        assert (
            archive.retention_state_in_transaction(reader, source).receipts_compacted_through_seq
            == 0
        )
    assert receipts.compact(context, pending, wait_for_source=False).compacted_receipts > 0
    with schedules.sessions() as db, pytest.raises(DomainError) as missing:
        try_lock_archive_retirement_in_transaction(
            db, source.model_copy(update={"node_id": "not-the-source"})
        )
    assert not isinstance(missing.value, ArchiveSourceBusy)


@pytest.mark.parametrize("verified_week", [140], indirect=True)
def test_prepared_batches_are_read_only_bounded_private_and_resumable(
    verified_week, settings, tmp_path, capsys
):
    from aris.apps.ops.identity import read_private

    schedules, definition, incoming, archive, *_ = verified_week
    source = incoming.batch.source
    before = retention_state(archive, source)
    original = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    prepared = prepare_verified_week_batch(schedules, definition, incoming.week)
    assert prepared == prepare_verified_week_batch(schedules, definition, incoming.week)
    assert len(prepared.batch.reports) == 128
    assert prepared.batch.reports[0].seq == incoming.batch.reports[0].seq
    assert retention_state(archive, source) == before
    config = WeeklyCoverageConfig(
        enabled=True, environment="test", database_url=settings.database_url, plans=(definition,)
    )
    config_path, output = tmp_path / "runtime.json", tmp_path / "next-batch.json"
    config_path.write_text(
        json.dumps({**config.model_dump(mode="json"), "database_url": settings.database_url})
    )
    config_path.chmod(0o600)
    args = [
        "--config",
        str(config_path),
        "--prepare-retirement",
        incoming.week.isoformat(),
        "--retirement-node",
        source.node_id,
        "--retirement-output",
        str(output),
    ]
    assert main(args) == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["payloads"] == 128 and captured["database_changed"] is False
    assert output.stat().st_mode & 0o777 == 0o600
    assert read_private(output, RetireVerifiedWeek) == prepared
    content = output.read_bytes()
    assert main(args) == 2
    assert output.read_bytes() == content
    symlink = tmp_path / "linked-batch.json"
    symlink.symlink_to(output)
    assert main([*args[:-1], str(symlink)]) == 2
    assert output.read_bytes() == content
    assert len(content) <= 65536
    assert retention_state(archive, source) == before
    assert main(["--config", str(config_path), "--retire-batch", str(output)]) == 0
    first = retention_state(archive, source)
    assert first.retired_through_seq == prepared.batch.reports[-1].seq
    following = prepare_verified_week_batch(schedules, definition, incoming.week)
    assert following.batch.id != prepared.batch.id
    assert following.batch.reports[0].seq == first.retired_through_seq + 1
    assert 1 <= len(following.batch.reports) <= 128
    retired = retire_verified_week_batch(
        schedules,
        definition,
        PayloadRetirementContext(request_id="fixture-second-prepared"),
        following,
    )
    assert retired.first_seq == following.batch.reports[0].seq
    assert retired.through_seq == following.batch.reports[-1].seq
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == original


def test_preparation_refuses_unclosed_weeks_or_a_paused_maintainer(verified_week):
    schedules, definition, incoming, archive, *_ = verified_week
    before = retention_state(archive, incoming.batch.source)
    with pytest.raises(DomainError) as future:
        prepare_verified_week_batch(schedules, definition, incoming.week + timedelta(days=7))
    assert future.value.code == "CONFLICT"
    paused = CoverageScheduleService(schedules.sessions, enabled=False)
    with pytest.raises(DomainError) as disabled:
        prepare_verified_week_batch(paused, definition, incoming.week)
    assert disabled.value.code == "WEEKLY_COVERAGE_NOT_CONFIGURED"
    assert retention_state(archive, incoming.batch.source) == before


@pytest.mark.parametrize("verified_week", [{"verify": False, "seal": False}], indirect=True)
def test_automatic_week_retention_verifies_seals_and_resumes_from_domain_commits(
    verified_week, monkeypatch
):
    from aris.apps.composition.weekly_retention_workflow import WeeklyRetentionWorkflow
    from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService

    schedules, definition, incoming, archive, *_ = verified_week
    work = WeekRetentionWorkService(
        schedules.sessions, (definition.id,), enabled=True, clock=schedules.clock
    )
    workflow = WeeklyRetentionWorkflow(schedules, work, (definition,))
    saved = schedules.verify_daily_week(CONTEXT, definition, incoming.week)
    assert len(schedules.evidence_review(definition, incoming.week).pending_days) == 7
    assert workflow.discover() == (1, False)
    assert workflow.discover() == (0, False)
    assert schedules.published_daily_results(definition, after_week=incoming.week) == ()
    actions, retired, compacted = [], 0, 0
    for _ in range(64):
        claim = work.claim()
        assert claim is not None
        outcome = workflow(claim.request)
        # Reconstruct the workflow after every independently committed action.
        # A crash before the cursor receipt must also safely replay that action.
        workflow = WeeklyRetentionWorkflow(schedules, work, (definition,))
        if outcome.detail.get("action") == "retired_payloads" and not retired:
            from aris.apps.composition.verified_week_retention import NextVerifiedWeekRetirement
            from aris.apps.composition.weekly_retention import preview_week_retention

            preview = preview_week_retention(schedules, definition, incoming.week)
            with monkeypatch.context() as patch:
                patch.setattr(workflow.receipts, "prepare", lambda *args: None)
                for blockers, reason in (
                    (("selected_day_ledger_changed",), "WAITING_DAY_LEDGER_REVIEW"),
                    (
                        ("selected_day_ledger_changed", "historical_shared_cells_unsealed"),
                        "WAITING_SHARED_SOURCE_SEAL",
                    ),
                ):
                    blocked = NextVerifiedWeekRetirement(
                        state="waiting",
                        preview=preview.model_copy(
                            update={"blockers": blockers, "payload_prefix": None}
                        ),
                    )
                    patch.setattr(
                        "aris.apps.composition.weekly_retention_workflow.retire_next_verified_week_batch",
                        lambda *args, result=blocked, **kw: result,
                    )
                    pending_review = workflow(claim.request)
                    assert (
                        pending_review.state,
                        pending_review.reason,
                        pending_review.next_due_at,
                    ) == ("waiting", reason, schedules.clock() + timedelta(days=1))
                    assert pending_review.detail["blockers"] == list(blockers)
            replayed = workflow(claim.request)
            assert replayed.detail.get("action") != "retired_payloads"
            assert work.finish(claim, replayed)
            retired += outcome.detail["retired_payloads"]
            compacted += replayed.detail.get("compacted_receipts", 0)
            continue
        assert work.finish(claim, outcome)
        actions.append(outcome.detail.get("action"))
        retired += outcome.detail.get("retired_payloads", 0)
        compacted += outcome.detail.get("compacted_receipts", 0)
        if outcome.state in {"waiting", "completed", "failed"}:
            break
    else:
        pytest.fail("Automatic maintenance did not reach a finite resting point")
    assert outcome.state in {"waiting", "completed"}, outcome
    assert "sealed_completed_build" in actions
    assert "retired_working_proofs" in actions
    assert retired > 0 and compacted > 0
    assert not schedules.evidence_review(definition, incoming.week).pending_days
    assert schedules.verify_daily_week(CONTEXT, definition, incoming.week) == saved
    position = retention_state(archive, incoming.batch.source)
    assert position.retired_through_seq > 0
    assert work.run_once(workflow).state == "idle"


def test_week_retention_nested_config_is_validated_without_accessing_database(
    verified_week, settings, tmp_path, monkeypatch, capsys
):
    from pydantic import ValidationError

    from aris.apps.ops.weekly_retention import WeeklyRetentionConfig

    _, definition, *_ = verified_week
    maintenance = WeeklyRetentionConfig(
        enabled=True, database_url=settings.database_url, plans=(definition,)
    )
    assert not maintenance.acceptance_artifacts_enabled
    with pytest.raises(ValidationError):
        WeeklyRetentionConfig.model_validate(
            {**maintenance.model_dump(), "acceptance_artifacts_enabled": True}
        )
    enabled = WeeklyRetentionConfig.model_validate(
        {
            **maintenance.model_dump(),
            "day_details_enabled": True,
            "derivation_artifacts_enabled": True,
            "acceptance_artifacts_enabled": True,
        }
    )
    assert enabled.acceptance_artifacts_enabled
    path = tmp_path / "maintenance.json"
    runtime = tmp_path / "weekly.json"
    reporting = WeeklyCoverageConfig(
        enabled=True,
        environment="test",
        database_url=settings.database_url,
        plans=(definition,),
        weekly_retention_config=path,
    )

    def write_private(target, value):
        data = value.model_dump(mode="json")
        data["database_url"] = value.database_url.get_secret_value()
        target.write_text(json.dumps(data))
        target.chmod(0o600)

    write_private(runtime, reporting)
    write_private(path, maintenance)

    def no_database(*args, **kwargs):
        pytest.fail("Configuration validation must not open a database")

    monkeypatch.setattr("aris.apps.ops.weekly_coverage.build_engine", no_database)
    assert main(["--config", str(runtime), "--validate"]) == 0
    assert json.loads(capsys.readouterr().out)["database_accessed"] is False
    changed = definition.model_copy(
        update={"calendar": definition.calendar.model_copy(update={"owner_id": uuid4()})}
    )
    write_private(path, maintenance.model_copy(update={"plans": (changed,)}))
    assert main(["--config", str(runtime), "--validate"]) == 2
    assert "failed" in capsys.readouterr().err
