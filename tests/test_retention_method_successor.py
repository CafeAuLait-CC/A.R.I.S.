"""A verified accounting handoff can replace a retired method's missing next week."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from aris.apps.composition.daily_coverage import verify_daily_coverage
from aris.apps.composition.lyra_coverage import (
    CoverageBuildTarget,
    LyraCoverageRuntimeConfig,
    build_lyra_coverage_components,
)
from aris.apps.composition.verified_week_retention import retire_next_verified_week_batch
from aris.apps.composition.weekly_retention import _successor_candidates, preview_week_retention
from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext, SealCompletedBuild
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_schemas import (
    CoverageMethodHandoff,
    ProcessingCoverageConfiguration,
)
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_schemas import AdvanceSourcePrefix
from aris.modules.lyra.source_prefix_service import SourcePrefixService
from aris.modules.lyra.trace_attestation_service import TraceAttestationService
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeRequest
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.lyra.usage_intervals import _reference
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from aris.modules.vega.usage_schemas import UsageObservationQuery
from aris.modules.vega.usage_service import VegaUsageObservations
from tests.test_heartbeat import beat, heartbeat
from tests.test_processing_coverage import attest
from tests.test_resource_telemetry import put, resource_batch
from tests.test_trace_consumer import CONTEXT as TRACE_CONTEXT
from tests.test_verified_week_retirement import (
    CONTEXT,
    admin_state,
    derivations,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    run_tick,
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


def advance_consumer(sessions, records, proofs, through, clock, boundary):
    if records.position().after_seq < through:
        receipt = records.consume(
            TRACE_CONTEXT,
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=records.configuration.fingerprint,
                expected_revision=records.position().revision,
                through_seq=through,
            ),
        )
        attest(proofs, records, records.exact(receipt.id))
    service = SourcePrefixService(
        sessions, proofs, configuration=records.configuration, clock=clock
    )
    for _ in range(16):
        current = service.status(records.configuration, boundary)
        if (
            current.latest is not None
            and current.latest.through_revision == current.source_revision
        ):
            return
        service.advance(
            TRACE_CONTEXT,
            AdvanceSourcePrefix(
                id=uuid4(),
                expected_configuration_fingerprint=records.configuration.fingerprint,
                previous=current.latest,
                limit=8,
            ),
        )
    pytest.fail("Fixture source prefix did not catch up")


@pytest.fixture
def accounting_successor(verified_week, settings, on_time_weekly_recording, request):
    schedules, previous, incoming, archive, graph, clock, client, _ = verified_week
    next_week = incoming.week + timedelta(days=7)
    following = weekly_report_period(previous.calendar, next_week)
    start = following.start_at + timedelta(hours=1)
    ceiling = archive.head(incoming.batch.source).highest_committed_seq
    frames = []
    for offset in range(2):
        payload = resource_batch(
            seq=ceiling + offset + 1, observed_at=start + timedelta(seconds=15 * offset)
        )
        payload["resources"]["compute"].update(reported_processes=0, gpus=[])
        payload["sent_at"] = datetime.now(UTC).isoformat()
        assert put(client, payload).status_code == 200
        frames.append(payload)
    assert (
        beat(
            client,
            heartbeat(
                seq=ceiling + 3,
                observed_at=(start + timedelta(seconds=30)).isoformat(),
                sent_at=datetime.now(UTC).isoformat(),
            ),
        ).status_code
        == 200
    )
    clock["now"] = max(clock["now"], datetime.now(UTC), start) + timedelta(seconds=60)
    for _ in range(12):
        assert not graph.run_once()["failures"]
    old = previous.configuration
    original = on_time_weekly_recording[0].evidence
    advance_consumer(
        schedules.sessions,
        original.records,
        original.attestations,
        ceiling + 3,
        schedules.clock,
        following.end_at,
    )
    with schedules.sessions() as db:
        cutover = _reference(
            VegaUsageObservations(schedules.sessions).observation_in_transaction(
                db,
                UsageObservationQuery(
                    agent_id=old.trace.agent_id,
                    node_id=old.trace.node_id,
                    message_id=frames[-1]["message_id"],
                    expected_seq=ceiling + 2,
                ),
            )
        )
    prefix = build_lyra_coverage_components(
        schedules.sessions,
        LyraCoverageRuntimeConfig(
            enabled=True,
            configuration=old,
            prepare_prefix=True,
            target=CoverageBuildTarget(
                id=uuid4(),
                query=UsageWindowQuery(
                    node_id=old.trace.node_id,
                    start_at=following.start_at,
                    end_at=cutover.compute_observed_at,
                    timezone=previous.calendar.timezone,
                ),
            ),
        ),
        clock=schedules.clock,
    )
    for _ in range(32):
        step = prefix.run_once()
        if step["state"] == "finished":
            break
    else:
        pytest.fail("Preserved predecessor did not finish")
    saved = prefix.service.windows.exact(step["snapshot_id"])
    rule = old.trace.continuity.model_copy(update={"owner_accounting": "independent_users"})
    trace = old.trace.model_copy(
        update={
            "consumer_id": "retention-handoff-fixture",
            "source_ref": "retention-handoff-fixture",
            "initial_after_seq": cutover.seq - 1,
            "continuity": rule,
        }
    )
    posting = old.recording.model_copy(
        update={
            "source_ref": "retention-handoff-fixture",
            "recording_start_at": cutover.compute_observed_at,
            "timing_fingerprint": residency_fingerprint(rule, trace.formation),
        }
    )
    configuration = ProcessingCoverageConfiguration.model_validate(
        {
            **old.model_dump(mode="json"),
            "trace": trace.model_dump(mode="json"),
            "recording": posting.model_dump(mode="json"),
            "handoff": CoverageMethodHandoff(
                snapshot_id=saved.request.id,
                snapshot_fingerprint=saved.fingerprint,
                predecessor_configuration_fingerprint=old.fingerprint,
                predecessor_posting_configuration_fingerprint=old.recording.fingerprint,
                predecessor_timing_fingerprint=old.recording.timing_fingerprint,
                prefix_start_at=following.start_at,
                cutover=cutover,
                ledger=saved.window.ledger,
            ).model_dump(mode="json"),
        }
    )
    records = UsageTraceConsumerService(
        schedules.sessions,
        archive,
        VegaUsageObservations(schedules.sessions),
        configuration=trace,
        clock=schedules.clock,
    )
    proofs = TraceAttestationService(schedules.sessions, records, clock=schedules.clock)
    if getattr(request, "param", None) == "later_idle":
        for offset, day in enumerate((2, 4, 6), start=4):
            payload = resource_batch(
                seq=ceiling + offset, observed_at=following.start_at + timedelta(days=day, hours=1)
            )
            payload["resources"]["compute"].update(reported_processes=0, gpus=[])
            payload["sent_at"] = datetime.now(UTC).isoformat()
            assert put(client, payload).status_code == 200
        clock["now"] = max(clock["now"], following.end_at) + timedelta(minutes=1)
        # This fixture also has a separate partition consumer. It remains live,
        # so it must genuinely advance; closing the replaced runtime must never
        # exempt that unrelated consumer's original source protections.
        advance_consumer(
            schedules.sessions,
            original.records,
            original.attestations,
            archive.head(incoming.batch.source).highest_committed_seq,
            schedules.clock,
            following.end_at,
        )
    advance_consumer(
        schedules.sessions,
        records,
        proofs,
        archive.head(incoming.batch.source).highest_committed_seq,
        schedules.clock,
        following.end_at,
    )
    definition = CoverageScheduleDefinition.model_validate(
        {
            **previous.model_dump(mode="json"),
            "configuration": configuration.model_dump(mode="json"),
            "calendar": {
                **previous.calendar.model_dump(mode="json"),
                "namespace": previous.calendar.namespace + "-handoff",
                "first_week": str(next_week),
            },
        }
    )
    config = WeeklyCoverageConfig(
        enabled=True,
        environment="test",
        database_url=settings.database_url,
        plans=(definition,),
        transaction_timeout_ms=30000,
    )
    clock["now"] = max(clock["now"], following.scheduled_for) + timedelta(minutes=1)
    for _ in range(96):
        result = run_tick(config, schedules, clock=schedules.clock)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("New-method next-week report did not finish")
    return SimpleNamespace(
        schedules=schedules,
        old=previous,
        new=definition,
        week=incoming.week,
        next_week=next_week,
        archive=archive,
        clock=clock,
        old_report=schedules.verify_daily_week(CONTEXT, previous, incoming.week),
        prefix=saved,
        following=following,
    )


def test_handoff_requires_exact_configured_and_checked_successor(accounting_successor, monkeypatch):
    f = accounting_successor
    s = f.schedules
    before = preview_week_retention(s, f.old, f.week, successor_definitions=(f.new,))
    assert before.successor_report_fingerprint is None
    for day in s.evidence_review(f.new, f.next_week).pending_days:
        verify_daily_coverage(s, f.new, day, record=True, transaction_timeout_ms=30000)
    assert preview_week_retention(s, f.old, f.week).successor_report_fingerprint is None
    report = s.verify_daily_week(CONTEXT, f.new, f.next_week)
    after = preview_week_retention(s, f.old, f.week, successor_definitions=(f.new,))
    assert after.successor_report_fingerprint == report.fingerprint
    assert after.replay_protected_before_at > before.replay_protected_before_at
    assert all(c.consumer_id for c in after.known_consumers)

    # Verify the immutable handoff again inside the actual locked retirement transaction.
    def changed(*args, **kwargs):
        raise DomainError("CONFLICT", "Fixture predecessor changed", 409)

    with monkeypatch.context() as patch:
        patch.setattr("aris.apps.composition.weekly_retention.verified_method_predecessor", changed)
        with pytest.raises(DomainError, match="predecessor changed"):
            retire_next_verified_week_batch(
                s,
                f.old,
                PayloadRetirementContext(request_id="handoff-changed"),
                week=f.week,
                expected_report_fingerprint=f.old_report.fingerprint,
                successor_definitions=(f.new,),
            )
    assert s.verify_daily_week(CONTEXT, f.old, f.week) == f.old_report
    with s.sessions() as db:
        assert UsageWindowRepository(db).get(f.prefix.request.id) == f.prefix


def test_handoff_cannot_match_wrong_calendar_or_unbound_old_method(accounting_successor):
    f = accounting_successor
    wrong = [
        f.new.model_copy(
            update={"calendar": f.new.calendar.model_copy(update={"timezone": "America/Phoenix"})}
        ),
        f.new.model_copy(
            update={"calendar": f.new.calendar.model_copy(update={"owner_id": uuid4()})}
        ),
        f.new.model_copy(
            update={
                "configuration": f.new.configuration.model_copy(
                    update={"gpu_uuids": ("GPU-other",)}
                )
            }
        ),
        f.new.model_copy(
            update={"configuration": f.new.configuration.model_copy(update={"handoff": None})}
        ),
    ]
    for candidate in wrong:
        assert candidate not in _successor_candidates(f.old, f.next_week, (candidate,))

    h = f.new.configuration.handoff
    for change in (
        {"predecessor_configuration_fingerprint": "0" * 64},
        {"predecessor_posting_configuration_fingerprint": "0" * 64},
        {"predecessor_timing_fingerprint": "0" * 64},
        {"prefix_start_at": f.following.start_at + timedelta(seconds=1)},
    ):
        candidate = f.new.model_copy(
            update={
                "configuration": f.new.configuration.model_copy(
                    update={"handoff": h.model_copy(update=change)}
                )
            }
        )
        assert candidate not in _successor_candidates(f.old, f.next_week, (candidate,))


def test_verified_handoff_releases_old_payloads_and_preserves_both_reports(accounting_successor):
    f = accounting_successor
    s = f.schedules
    for day in s.evidence_review(f.new, f.next_week).pending_days:
        verify_daily_coverage(s, f.new, day, record=True, transaction_timeout_ms=30000)
    report = s.verify_daily_week(CONTEXT, f.new, f.next_week)
    maintenance = CompletedBuildMaintenance(s.sessions, clock=s.clock)
    with s.sessions() as db:
        needed = []
        for id in RetentionRepository(db).coverage_build_ids(
            f.old.configuration.trace.node_id, 128
        ):
            plan = CoverageBuildRepository(db).get(id)
            if plan.target_revision == plan.start_revision or BuildSealRepository(db).get(id):
                continue
            saved = UsageWindowRepository(db).get(plan.window_id)
            needed.append((id, saved.fingerprint))
    for id, fingerprint in needed:
        maintenance.seal(
            BuildProofMaintenanceContext(request_id="fixture-handoff-exit-seal"),
            SealCompletedBuild(
                plan_id=id,
                expected_snapshot_fingerprint=fingerprint,
                before=f.following.end_at,
                timezone=f.old.calendar.timezone,
            ),
        )
    deleted = 0
    for _ in range(8):
        result = retire_next_verified_week_batch(
            s,
            f.old,
            PayloadRetirementContext(request_id="fixture-handoff-old-week-exit"),
            week=f.week,
            expected_report_fingerprint=f.old_report.fingerprint,
            successor_definitions=(f.new,),
        )
        if result.state == "complete":
            break
        assert result.state == "retired", result.preview.model_dump(
            include={"blockers", "pending_work", "known_consumers", "payload_prefix"}
        )
        deleted += result.receipt.retired_payloads
    else:
        pytest.fail("Old accounting week did not finish retiring")
    assert deleted > 0
    assert s.verify_daily_week(CONTEXT, f.old, f.week) == f.old_report
    assert s.verify_daily_week(CONTEXT, f.new, f.next_week) == report
    with s.sessions() as db:
        assert UsageWindowRepository(db).get(f.prefix.request.id) == f.prefix
