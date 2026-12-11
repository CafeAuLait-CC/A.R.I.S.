"""Independent user hours and one physical GPU timeline across durable reporting."""

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import AccessScope
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.scheduler.schemas import SchedulerContext
from aris.interfaces.usage.weekly_daily_export import weekly_daily_csv, weekly_daily_html
from aris.interfaces.usage.weekly_service import WeeklyUsageRead, _daily_report
from aris.modules.lyra.coverage_rollup import roll_up_saved_coverage
from aris.modules.lyra.coverage_schemas import (
    CoverageMethodHandoff,
    ProcessingCoverageConfiguration,
)
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.derivation_service import UsageDerivationService
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead, UsagePostingConfiguration
from aris.modules.lyra.ledger_service import UsageLedgerService
from aris.modules.lyra.models import UsageLedgerClaim
from aris.modules.lyra.quota_evidence_schemas import QuotaEvidenceSelection
from aris.modules.lyra.quota_evidence_service import HistoricalQuotaEvidenceService
from aris.modules.lyra.recorded_model_totals import RecordedModelAmount
from aris.modules.lyra.reservation_links import ResidencyReservationService
from aris.modules.lyra.residency_attribution import ResidencyAttributionService
from aris.modules.lyra.residency_evidence_schemas import ResidencyRunReference
from aris.modules.lyra.residency_evidence_service import ResidencyRunEvidenceService
from aris.modules.lyra.residency_sessions import (
    ResidencyFormationRule,
    build_residency_sessions,
    residency_fingerprint,
)
from aris.modules.lyra.residency_state import advance_residency_formation
from aris.modules.lyra.run_recording_schemas import ClosedRunRecordingRequest
from aris.modules.lyra.run_recording_service import ClosedRunRecordingService
from aris.modules.lyra.trace_attestation_service import TraceAttestationService
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConfiguration,
    UsageTraceConsumeRequest,
)
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.lyra.trace_state import UsageContinuityRule, advance_usage_trace
from aris.modules.lyra.usage_history_service import UsageHistoryService
from aris.modules.lyra.usage_intervals import _reference
from aris.modules.lyra.weekly_from_daily import DailyWindowReference, WeeklyFromDailyReader
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.lyra.window_snapshot_schemas import CaptureUsageWindow, WindowManifestSelection
from aris.modules.lyra.window_snapshot_service import UsageWindowSnapshotService
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.current_policy_usage import CurrentUsageNode
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import WeeklyReportPlan
from aris.modules.nova.usage_link_service import ReservationUsageLinkService
from aris.modules.vega.models import Node
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from aris.modules.vega.usage_service import VegaUsageObservations
from tests.test_administration import NOW, admin_state
from tests.test_historical_usage_facts import owner, ownership
from tests.test_mapping_history import assign, history_state
from tests.test_processing_coverage import attest, capture_request
from tests.test_resource_telemetry import put, resource_batch
from tests.test_trace_consumer import CONTEXT
from tests.test_usage_interval_candidates import frame
from tests.test_usage_ledger import POST

__all__ = ["admin_state", "history_state"]
RULE = UsageContinuityRule(max_gap_seconds=45, owner_accounting="independent_users")
FORMATION = ResidencyFormationRule(minimum_intervals=1, minimum_duration_seconds=0)


def test_historical_policy_timing_requires_an_explicit_equivalent_method_handoff():
    cutover = _reference(frame(3600, 3))
    legacy = residency_fingerprint(UsageContinuityRule(max_gap_seconds=45), FORMATION)
    posting = UsagePostingConfiguration(
        source_ref="shared-policy-fixture",
        recording_start_at=cutover.compute_observed_at,
        timing_fingerprint=residency_fingerprint(RULE, FORMATION),
    )
    trace = UsageTraceConfiguration(
        consumer_id="shared-policy-fixture",
        source_ref="shared-policy-fixture",
        agent_id=cutover.agent_id,
        node_id=cutover.node_id,
        initial_after_seq=cutover.seq - 1,
        continuity=RULE,
        formation=FORMATION,
    )
    config = ProcessingCoverageConfiguration(
        trace=trace,
        recording=posting,
        gpu_uuids=("GPU-a",),
        handoff=CoverageMethodHandoff(
            snapshot_id=uuid4(),
            snapshot_fingerprint="a" * 64,
            predecessor_configuration_fingerprint="b" * 64,
            predecessor_posting_configuration_fingerprint="c" * 64,
            predecessor_timing_fingerprint=legacy,
            prefix_start_at=cutover.compute_observed_at - timedelta(hours=1),
            cutover=cutover,
            ledger=UsageLedgerHead(node_id=cutover.node_id, revision=0),
        ),
    )
    schedule = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="shared-policy-fixture",
            report_type="usage.node",
            owner_id=uuid4(),
            scope=AccessScope(type="node", id=cutover.node_id),
            timezone="UTC",
            first_week=NOW.date() - timedelta(days=NOW.weekday()),
        ),
        configuration=config,
        daily_rollups=True,
    )
    node = CurrentUsageNode(
        node_id=cutover.node_id,
        expected_posting_configuration_fingerprint=posting.fingerprint,
        expected_timing_fingerprint=posting.timing_fingerprint,
        expected_coverage_configuration_fingerprint=config.fingerprint,
        coverage_schedule=schedule,
    )
    assert node.accepts_historical_timing(legacy)
    assert not node.model_copy(update={"coverage_schedule": None}).accepts_historical_timing(legacy)
    assert not node.accepts_historical_timing(
        residency_fingerprint(UsageContinuityRule(max_gap_seconds=44), FORMATION)
    )
    assert not node.accepts_historical_timing("0" * 64)
    old_amount = RecordedModelAmount(
        model="Fixture GPU",
        timing_fingerprint=legacy,
        posting_configuration_fingerprint="c" * 64,
        recorded_microseconds=60_000_000,
        start_at=cutover.compute_observed_at - timedelta(minutes=1),
        end_at=cutover.compute_observed_at,
    )
    assert node.accepts_model_amount(old_amount)
    assert not node.accepts_model_amount(
        old_amount.model_copy(update={"end_at": cutover.compute_observed_at + timedelta(seconds=1)})
    )
    assert not node.accepts_model_amount(
        old_amount.model_copy(update={"posting_configuration_fingerprint": "d" * 64})
    )
    new_amount = old_amount.model_copy(
        update={
            "timing_fingerprint": posting.timing_fingerprint,
            "posting_configuration_fingerprint": posting.fingerprint,
            "start_at": cutover.compute_observed_at,
            "end_at": cutover.compute_observed_at + timedelta(minutes=1),
        }
    )
    assert node.accepts_model_amount(new_amount)
    assert not node.accepts_model_amount(
        new_amount.model_copy(
            update={"start_at": cutover.compute_observed_at - timedelta(seconds=1)}
        )
    )


def test_shared_users_keep_full_independent_time_and_one_users_processes_are_not_multiplied():
    facts = [frame(i * 15, i * 2 + 1, count=2, shared=True) for i in range(5)]
    whole = build_residency_sessions(facts, continuity=RULE, formation=FORMATION)
    assert len(whole.sessions) == 2
    assert {run.uid: run.observed_microseconds for run in whole.sessions} == {
        1001: 60_000_000,
        1002: 60_000_000,
    }
    trace = residency = anchor = None
    for fact in facts:
        step = advance_usage_trace(trace, fact, rule=RULE, anchor=anchor)
        formed = advance_residency_formation(residency, step, continuity=RULE, formation=FORMATION)
        trace, residency, anchor = step.checkpoint, formed.checkpoint, fact
    assert {run.uid: run.observed_microseconds for run in residency.open_runs} == {
        1001: 60_000_000,
        1002: 60_000_000,
    }
    one = build_residency_sessions(
        [frame(), frame(15, 3, count=5), frame(30, 5, count=3)],
        continuity=RULE,
        formation=FORMATION,
    )
    assert len(one.sessions) == 1 and one.sessions[0].observed_microseconds == 30_000_000
    changing = [
        frame(0, 1, username="fixture-user-0"),
        frame(15, 2, count=2, shared=True),
        frame(30, 3, count=2, shared=True),
        frame(45, 4, username="fixture-user-0"),
        frame(60, 5, username="fixture-user-0"),
    ]
    dynamic = build_residency_sessions(changing, continuity=RULE, formation=FORMATION)
    assert {run.uid: run.observed_microseconds for run in dynamic.sessions} == {
        1001: 60_000_000,
        1002: 15_000_000,
    }
    old = UsageContinuityRule(max_gap_seconds=45)
    assert "owner_accounting" not in old.model_dump()
    legacy = build_residency_sessions(facts, continuity=old, formation=FORMATION)
    assert not legacy.sessions and legacy.rule_fingerprint != whole.rule_fingerprint


@pytest.mark.parametrize("alias", [False, True, "partial"])
def test_original_shared_sources_post_independent_claims_and_preserve_physical_day(
    history_state, client, alias
):
    state = history_state
    _, sessions, _, actor, users, clock, identities = state
    assign(state, 0, user=0, username="linux-a")
    assigned = assign(state, 0, user=0 if alias else 1, username="linux-b")
    with sessions.begin() as db:
        db.get(Node, "node-a").agent_id = "agent-a"
    for index in range(6):
        payload = resource_batch(
            seq=3 + index, observed_at=NOW + timedelta(seconds=10 + 15 * index)
        )
        compute = payload["resources"]["compute"]
        people = (
            [owner(1001, "linux-a")]
            if alias == "partial" and index == 0
            else [owner(1001, "linux-a"), owner(1002, "linux-b")]
        )
        count = len(people) if index < 5 else 0
        compute.update(
            reported_processes=count,
            gpus=[{"gpu_uuid": "GPU-a", "reported_processes": count}] if count else [],
        )
        ownership(payload, people if count else [])
        assert put(client, payload).status_code == 200
    clock["now"] = max(datetime.now(UTC), NOW + timedelta(days=1))

    def now():
        return clock["now"]

    archive, observations = VegaUsageArchive(sessions, clock=now), VegaUsageObservations(sessions)
    config = UsageTraceConfiguration(
        consumer_id="shared-residency-fixture",
        source_ref="shared-residency-v1",
        agent_id="agent-a",
        node_id="node-a",
        initial_after_seq=2,
        continuity=RULE,
        formation=FORMATION,
    )
    trace = UsageTraceConsumerService(
        sessions, archive, observations, configuration=config, clock=now
    )
    source = UsageDerivationService(
        sessions,
        observations,
        ResidencyAttributionService(sessions, identities),
        ResidencyReservationService(sessions, ReservationUsageLinkService(sessions, clock=now)),
        clock=now,
    )
    recording = UsagePostingConfiguration(
        source_ref="shared-residency-recording-v1",
        recording_start_at=NOW,
        timing_fingerprint=residency_fingerprint(RULE, FORMATION),
    )
    ledger = UsageLedgerService(sessions, source, configuration=recording, clock=now)
    writer = ClosedRunRecordingService(
        sessions,
        ResidencyRunEvidenceService(sessions, archive, clock=now),
        archive,
        source,
        ledger,
        clock=now,
    )
    records = []
    for revision, through in enumerate((7, 8)):
        result = trace.consume(
            CONTEXT,
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=config.fingerprint,
                expected_revision=revision,
                through_seq=through,
            ),
        )
        records.append(trace.exact(result.id))
    assert len(records[-1].closed_runs) == 2
    for closed in records[-1].closed_runs:
        write_request = ClosedRunRecordingRequest(
            id=uuid4(),
            reference=ResidencyRunReference(
                record_id=records[-1].request.id,
                expected_record_fingerprint=records[-1].fingerprint,
                run_id=closed.run.id,
                source_cutoff=now(),
            ),
            expected_trace_configuration_fingerprint=config.fingerprint,
            expected_recording_configuration_fingerprint=recording.fingerprint,
            identity_revision=assigned.revision,
        )
        if alias == "partial":
            with pytest.raises(DomainError) as rejected:
                writer.record(POST, write_request)
            assert rejected.value.code == "USAGE_NEEDS_REVIEW"
            with sessions() as db:
                assert UsageLedgerRepository(db).head("node-a").revision == 0
            return
        result = writer.record(POST, write_request)
        assert result.ledger.effect in {"recorded", "already_recorded"}
    proofs = TraceAttestationService(sessions, trace, clock=now)
    configuration = ProcessingCoverageConfiguration(
        method="indexed_sampled_residency_edges",
        trace=config,
        recording=recording,
        gpu_uuids=("GPU-a",),
    )
    coverage = ProcessingCoverageService(
        sessions, proofs, archive, identities, configuration=configuration, clock=now
    )
    start, end = NOW + timedelta(seconds=10), NOW + timedelta(seconds=70)
    manifests = []
    for record in records:
        proof = attest(proofs, trace, record)
        manifests.append(
            coverage.record(CONTEXT, capture_request(coverage, proof, start, end)).manifest
        )
    with sessions() as db:
        repo = UsageLedgerRepository(db)
        head = repo.head("node-a")
        assert len(repo.prefix(head)) == (1 if alias else 2)
        ceiling = archive.head_in_transaction(
            db, UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a")
        )
    windows = UsageWindowSnapshotService(
        sessions, coverage, archive, identities, configuration=configuration, clock=now
    )
    request = CaptureUsageWindow(
        id=uuid4(),
        query=UsageWindowQuery(node_id="node-a", start_at=start, end_at=end),
        expected_configuration_fingerprint=configuration.fingerprint,
        expected_source_fingerprint=ceiling.fingerprint,
        ledger=head,
        manifests=tuple(
            WindowManifestSelection(id=m.analysis.request.id, fingerprint=m.fingerprint)
            for m in manifests
        ),
    )
    saved = windows.capture(CONTEXT, request).snapshot
    assert saved.window.coverage == "complete"
    assert saved.window.verified_usage_microseconds == 60_000_000
    assert len(saved.window.cells) == 1
    expected_users = {UUID(users[0])} if alias else {UUID(id) for id in users}
    assert set(saved.window.cells[0].credited_owner_ids) == expected_users
    reader = UsageWindowReader(sessions, personal_node_projection=True, clock=now)
    with sessions.begin() as db:
        own_permission, all_permission, own_role, all_role = (str(uuid4()) for _ in range(4))
        db.add_all(
            [
                Permission(id=own_permission, name="usage.read_own"),
                Permission(id=all_permission, name="usage.read_all"),
                Role(id=own_role, name="shared-own"),
                Role(id=all_role, name="shared-all"),
            ]
        )
        db.flush()
        db.add_all(
            [
                RolePermission(role_id=own_role, permission_id=own_permission),
                RolePermission(role_id=all_role, permission_id=all_permission),
            ]
        )
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(actor),
                role_id=all_role,
                scope_type="node",
                scope_id="node-a",
            )
        )
        db.add_all(
            RoleBinding(
                id=str(uuid4()),
                user_id=user,
                role_id=own_role,
                scope_type="node",
                scope_id="node-a",
            )
            for user in users
        )
    with pytest.raises(DBAPIError), sessions.begin() as db:
        claim = db.query(UsageLedgerClaim).first()
        claim.owner_id = users[1] if claim.owner_id == users[0] else users[0]
    for user in users:
        with sessions() as db:
            result = reader.read_in_transaction(
                db,
                ActorContext(actor_id=actor, request_id="shared-node"),
                request.id,
                node_id="node-a",
                mode="node",
            )
        # Public member reads retain authentication and strip every co-user ID.
        with sessions() as db:
            own = reader.read_in_transaction(
                db,
                ActorContext(actor_id=UUID(user), request_id="shared-own"),
                request.id,
                node_id="node-a",
                mode="mine",
            )
        expected_usage = 60_000_000 if UUID(user) in expected_users else 0
        assert own.verified_usage_microseconds == own.recorded_microseconds == expected_usage
        assert all(cell.owner_id == UUID(user) and not cell.shared_owner_ids for cell in own.cells)
        daily = roll_up_saved_coverage(own, "day")
        assert sum(row.microseconds for row in daily.buckets[0].durations) == expected_usage
        evidence = HistoricalQuotaEvidenceService(sessions, clock=now).read(
            ActorContext(actor_id=UUID(user), request_id="shared-personal-evidence"),
            QuotaEvidenceSelection(
                snapshot_id=request.id,
                expected_snapshot_fingerprint=saved.fingerprint,
                node_id="node-a",
                owner_id=UUID(user),
            ),
        )
        assert evidence.total_usage_microseconds == expected_usage
        assert sum(item.observed_microseconds for item in evidence.models) == expected_usage
        with sessions() as db, pytest.raises(DomainError) as denied:
            reader.read_in_transaction(
                db,
                ActorContext(actor_id=UUID(user), request_id="shared-denied"),
                request.id,
                node_id="node-a",
                mode="node",
            )
        assert denied.value.code == "PERMISSION_DENIED"
    physical = roll_up_saved_coverage(result, "day")
    assert physical.verified_usage_microseconds == 60_000_000
    assert set(physical.buckets[0].durations[0].credited_owner_ids) == expected_users
    week = NOW.date() - timedelta(days=NOW.weekday())
    definition = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="shared-gpu-week-fixture",
            report_type="usage.node",
            owner_id=actor,
            scope=AccessScope(type="node", id="node-a"),
            timezone="UTC",
            first_week=week,
        ),
        configuration=configuration,
        daily_rollups=True,
    )
    daily_reader = WeeklyFromDailyReader(reader)
    for target in daily_coverage_targets(definition, week):
        day = windows.capture(
            CONTEXT, request.model_copy(update={"id": target.snapshot_id, "query": target.query})
        ).snapshot
        daily_reader.save_day(
            ActorContext(actor_id=actor, request_id="shared-save-day"),
            target.query,
            DailyWindowReference(
                snapshot_id=target.snapshot_id, snapshot_fingerprint=day.fingerprint
            ),
        )
    schedules = CoverageScheduleService(sessions, enabled=True, clock=now)
    ctx = SchedulerContext(request_id="shared-gpu-week")
    schedules.select(ctx, definition)
    report = schedules.complete_daily(ctx, definition, week)
    assert report.report.verified_usage_microseconds == 60_000_000
    weekly = CoverageScheduleReader(
        sessions, (definition.id,), include_node_for_personal=True, clock=now
    )
    for user in users:
        with sessions() as db:
            own_week = weekly.report_in_transaction(
                db,
                ActorContext(actor_id=UUID(user), request_id="shared-personal-week"),
                report.id,
                node_id="node-a",
                mode="mine",
            )
        assert own_week.verified_usage_microseconds == (
            60_000_000 if UUID(user) in expected_users else 0
        )
        assert all(
            row.owner_id == UUID(user) and not row.shared_owner_ids for row in own_week.durations
        )
        labels = {owner: f"Fixture member {index}" for index, owner in enumerate(users)}
        own_csv = weekly_daily_csv(own_week, labels, {}).decode("utf-8-sig")
        own_html = weekly_daily_html(own_week, labels, {}).decode()
        assert "shared_owner_ids" not in own_csv
        assert all(
            other not in own_csv and labels[other] not in own_html and labels[other] not in own_csv
            for other in users
            if other != user
        )
    with sessions() as db:
        node_week = weekly.report_in_transaction(
            db,
            ActorContext(actor_id=actor, request_id="shared-node-week"),
            report.id,
            node_id="node-a",
            mode="node",
            include_owner_usage=True,
        )
    assert node_week.verified_usage_microseconds == 60_000_000
    assert [row.recorded_microseconds for row in node_week.owner_usage] == [60_000_000] * len(
        expected_users
    )
    if alias:
        return
    surface = SimpleNamespace(
        history=UsageHistoryService(sessions, clock=now), coverage_plans=weekly, gpu_labels=None
    )
    with sessions() as db:
        detail = _daily_report(
            surface,
            db,
            ActorContext(actor_id=actor, request_id="shared-week-display"),
            WeeklyUsageRead(
                node_id="node-a",
                mode="node",
                id=report.id,
                source="daily_rollups",
                include_labels=True,
            ),
            "json",
        )
    assert set(detail.labels) == set(users)
    credited = next(row for row in node_week.durations if row.shared_owner_ids)
    primary, secondary = map(str, credited.credited_owner_ids)
    labels = {primary: "Alex", secondary: "<Bo, Jr.>"}
    for state in ("recorded", "unknown"):
        row = (
            credited
            if state == "recorded"
            else credited.model_copy(
                update={
                    "state": "unknown",
                    "owner_id": None,
                    "shared_owner_ids": (UUID(secondary),),
                }
            )
        )
        view = node_week.model_copy(
            update={
                "durations": (row,),
                "verified_usage_microseconds": 60_000_000 if state == "recorded" else 0,
            }
        )
        exported = list(
            csv.DictReader(io.StringIO(weekly_daily_csv(view, labels, {}).decode("utf-8-sig")))
        )
        [duration] = [entry for entry in exported if entry["record_type"] == "duration"]
        assert duration["owner_id"] == (primary if state == "recorded" else "")
        assert json.loads(duration["shared_owner_ids"]) == [secondary]
        assert json.loads(duration["shared_display_names"]) == ["<Bo, Jr.>"]
        assert duration["state"] == state and duration["microseconds"] == "60000000"
        html = weekly_daily_html(view, labels, {}).decode()
        assert "&lt;Bo, Jr.&gt;" in html and "<Bo, Jr.>" not in html
        assert ("Alex" in html) == (state == "recorded")
