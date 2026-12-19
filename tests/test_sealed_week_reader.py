from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4, uuid5

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import Permission, Role, RolePermission
from aris.core.access.schemas import AccessScope
from aris.core.audit import AuditEntry
from aris.core.commands.models import CommandRecord
from aris.core.commands.schemas import ActorContext, CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.weekly_from_daily import WeeklyFromDailyQuery, weekly_from_daily
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import window_snapshot_fingerprint
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    CoverageScheduleStatus,
    DailyCoveragePeriodResult,
    VerifiedDailyCoverageRevision,
)
from aris.modules.nova.daily_coverage_calendar import (
    daily_coverage_targets,
    revision_coverage_target,
)
from aris.modules.nova.report_calendar import WeeklyReportPlan
from aris.modules.nova.report_correction_commands import PublishReportCorrectionCommand
from aris.modules.nova.report_correction_models import SharedWeekCandidateRow
from aris.modules.nova.report_correction_repo import (
    ReportCorrectionWorkRepository,
    ReportPublicationRepository,
)
from aris.modules.nova.report_correction_schemas import (
    ReportCorrectionChoice,
    ReportCorrectionRequest,
    ReportCorrectionWork,
    ReportVersionReference,
    SelectedReportDay,
    StoredReportPublication,
)
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.report_publication_service import ReportPublicationService
from aris.modules.nova.report_selection import ReportVersionRead
from aris.modules.nova.saved_day_reader import selected_node_day, selected_personal_day
from aris.modules.nova.shared_week_candidate_repo import ACTION
from aris.modules.nova.shared_week_candidates import (
    SharedWeekCandidateService,
    reviewed_shared_detail_ids_in_transaction,
)
from aris.modules.nova.shared_week_reader import SharedWeekRevisionReader
from aris.modules.vega.models import AgentArchiveState, Node
from tests import test_shared_day_revision as daily
from tests.test_member_portal_core import members as members
from tests.test_member_portal_core import register


def event(db, id, at):
    db.add(
        DomainEvent(
            event_id=str(id),
            event_type="test.capture",
            aggregate_type="test",
            aggregate_id=str(id),
            aggregate_version=1,
            occurred_at=at,
            recorded_at=at,
            actor="test",
            correlation_id=str(id),
            causation_id=str(id),
            payload={},
        )
    )
    db.flush()


def with_snapshot_id(snapshot, id):
    updated = snapshot.model_copy(
        update={"request": snapshot.request.model_copy(update={"id": id})}
    )
    return updated.model_copy(update={"fingerprint": window_snapshot_fingerprint(updated)})


@pytest.fixture
def closed_shared_week(members, monkeypatch):
    manager, admin, _, _ = members
    member = register(manager, admin)
    monkeypatch.setattr(daily, "B", member)
    monday = daily.START - timedelta(days=daily.START.weekday())
    now = monday + timedelta(days=8)
    week = monday.date()
    monkeypatch.setattr(daily, "START", monday + timedelta(days=2))
    monkeypatch.setattr(daily, "END", monday + timedelta(days=3))
    plan = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="test",
            report_type="usage.node",
            owner_id=admin,
            scope=AccessScope(type="node", id="node-a"),
            timezone="UTC",
            first_week=week,
        ),
        configuration=daily.snapshot().window.configuration,
        daily_rollups=True,
    )
    targets = daily_coverage_targets(plan, week)
    samples = []
    for i in range(7):
        start = monday + timedelta(days=i)
        monkeypatch.setattr(daily, "START", start)
        monkeypatch.setattr(daily, "END", start + timedelta(days=1))
        saved = with_snapshot_id(daily.snapshot(), targets[i].snapshot_id)
        samples.append(daily.selection(saved)["rollup"])
        if i == 2:
            reviewed = saved
            proof = daily.proof(reviewed, "GPU-A")
            other = daily.proof(reviewed, "GPU-B")
            second = daily.hashed(
                other.model_copy(
                    update={
                        "request": other.request.model_copy(update={"first_seq": 8, "last_seq": 12})
                    }
                )
            )
            newer = daily.selection(daily.snapshot(revised=True))
    query = WeeklyFromDailyQuery(node_id="node-a", week=week, timezone="UTC")
    period = daily.hashed(
        DailyCoveragePeriodResult.model_construct(
            id=uuid5(plan.id, week.isoformat()),
            schedule_id=plan.id,
            definition_fingerprint=plan.fingerprint,
            week=week,
            report=weekly_from_daily(query, tuple(samples)),
            created_at=now,
            event_id=uuid4(),
        )
    )
    reference = ReportVersionReference(id=period.id, fingerprint=period.fingerprint)
    sources = ReportCorrectionSources(
        manager.sessions, manager.administration.namespace, (plan,), clock=lambda: now
    )
    reader = SharedWeekRevisionReader(sources)
    actor = ActorContext(actor_id=admin, request_id="sealed-week")
    with manager.sessions.begin() as db:
        role = db.scalars(select(Role).where(Role.name == "admin")).one()
        perm = Permission(id=str(uuid4()), name="usage.correct_reports")
        db.add(perm)
        db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=perm.id))
        status = CoverageScheduleStatus(
            definition=plan, next_week=week, revision=1, created_at=monday, updated_at=monday
        )
        reports = CoverageScheduleRepository(db)
        reports.append(status)
        event(db, period.event_id, now)
        reports.complete_daily(status, period)
        event(db, reviewed.event_id, reviewed.created_at)
        UsageWindowRepository(db).append(reviewed)
        for rollup in samples:
            DailyUsageRollupRepository(db).insert(rollup)
    return SimpleNamespace(
        manager=manager,
        member=member,
        admin=admin,
        plan=plan,
        sources=sources,
        reader=reader,
        period=period,
        actor=actor,
        reference=reference,
        reviewed=reviewed,
        proof=proof,
        second=second,
        newer=newer,
        samples=samples,
        now=now,
        week=week,
        query=query,
    )


def test_reader_revises_only_audited_days_of_the_current_closed_week(
    closed_shared_week, monkeypatch
):
    state = closed_shared_week
    manager, admin, plan, sources = state.manager, state.admin, state.plan, state.sources
    reader, actor, period = state.reader, state.actor, state.period
    reference, reviewed, proof, second = state.reference, state.reviewed, state.proof, state.second
    newer, samples, now, week, query = (
        state.newer,
        state.samples,
        state.now,
        state.week,
        state.query,
    )
    with pytest.raises(DomainError) as missing:
        reader.read(actor, plan.id, reference, reference)
    assert missing.value.code == "NOT_FOUND"
    with manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(proof, actor, now)
    result = reader.read(actor, plan.id, reference, reference)
    assert result.original == result.selected == reference
    assert [i for i, d in enumerate(result.days) if d.revision_fingerprint] == [2]
    assert result.days[2].evidence_fingerprints == (proof.fingerprint,)
    assert (
        sum(r.microseconds for r in result.days[2].durations if r.state == "recorded") == 12_000_000
    )
    assert result == reader.read(actor, plan.id, reference, reference)
    candidates = SharedWeekCandidateService(sources)

    def maintenance_ids():
        with manager.sessions() as db:
            return reviewed_shared_detail_ids_in_transaction(db, plan, period, now=now)

    assert not maintenance_ids()
    with pytest.raises(DomainError) as changed:
        candidates.review(actor, plan.id, reference, reference, "e" * 64)
    assert changed.value.code == "CONFLICT"
    with manager.sessions() as db:
        assert not db.scalar(select(func.count()).select_from(SharedWeekCandidateRow))
        assert not db.scalar(
            select(func.count()).select_from(AuditEntry).where(AuditEntry.action == ACTION)
        )
    if manager.sessions.kw["bind"].dialect.name == "postgresql":
        gate = Barrier(2)

        def review_once(_):
            gate.wait(timeout=10)
            return candidates.review(actor, plan.id, reference, reference, result.fingerprint)

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(review_once, range(2))) == [result, result]
    else:
        assert candidates.review(actor, plan.id, reference, reference, result.fingerprint) == result
    assert maintenance_ids() == {reviewed.request.id}
    with manager.sessions() as db:
        assert not ReportPublicationRepository(db).current(period.id)
    with pytest.raises(DomainError) as stale:
        reader.read(
            actor, plan.id, reference, ReportVersionReference(id=uuid4(), fingerprint="f" * 64)
        )
    assert stale.value.code == "CONFLICT"
    with pytest.raises(DomainError) as denied:
        reader.read(
            ActorContext(actor_id=uuid4(), request_id="forbidden"), plan.id, reference, reference
        )
    assert denied.value.code == "PERMISSION_DENIED"

    # A separately published day selection keeps the original seal but adds its own verified use.
    command_id, work_id = uuid4(), uuid4()
    choice = ReportCorrectionChoice(
        plan_id=plan.id,
        original=reference,
        expected_current=None,
        action="use_revision",
        day=newer["selected_day"].day,
        work_id=work_id,
        expected_verified_fingerprint="d" * 64,
    )
    selected_days = list(samples)
    selected_days[2] = newer["rollup"]
    publication = daily.hashed(
        StoredReportPublication.model_construct(
            id=uuid5(command_id, "aris.nova.report-publication"),
            namespace=sources.namespace,
            revision=1,
            request=choice,
            definition_fingerprint=plan.fingerprint,
            week=week,
            selected_days=(
                SelectedReportDay(
                    day=choice.day,
                    work_id=work_id,
                    revision_id=uuid4(),
                    verified_fingerprint=choice.expected_verified_fingerprint,
                ),
            ),
            report=weekly_from_daily(query, tuple(selected_days)),
            command_id=command_id,
            published_by=admin,
            request_id=actor.request_id,
            published_at=now,
        )
    )
    with manager.sessions.begin() as db:
        db.add(
            CommandRecord(
                id=str(command_id),
                actor_id=str(admin),
                key_sha256="1" * 64,
                command_type="usage.publish_report_correction",
                scope_type="node",
                scope_id="node-a",
                fingerprint="2" * 64,
                request_id=actor.request_id,
                parameters={},
                state="succeeded",
                created_at=now,
                completed_at=now,
            )
        )
        db.flush()
        event(db, newer["selected"].event_id, now)
        UsageWindowRepository(db).append(newer["selected"])
        DailyUsageRollupRepository(db).insert(newer["rollup"])
        assert ReportPublicationRepository(db).insert(publication)
    with pytest.raises(DomainError, match="selected weekly report changed"):
        reader.read(actor, plan.id, reference, reference)
    selected = reader.read(actor, plan.id, reference, publication.reference)
    assert selected.original == reference and selected.selected == publication.reference
    assert selected.days[2].evidence_fingerprints == (proof.fingerprint,)
    assert (
        sum(r.microseconds for r in selected.days[2].durations if r.state == "recorded")
        == 22_000_000
    )
    assert not maintenance_ids()
    assert (
        candidates.review(actor, plan.id, reference, publication.reference, selected.fingerprint)
        == selected
    )

    def missing_detail(*args):
        pytest.fail("A reviewed weekly candidate reread historical day intervals")

    monkeypatch.setattr(UsageWindowRepository, "get", missing_detail)
    assert maintenance_ids() == {reviewed.request.id, newer["selected"].request.id}
    assert (
        candidates.review(actor, plan.id, reference, publication.reference, selected.fingerprint)
        == selected
    )
    with manager.sessions() as db:
        assert (
            candidates.current_in_transaction(db, actor, plan.id, reference, publication.reference)
            == selected
        )
        assert (
            candidates.read_in_transaction(db, actor, plan.id, reference, result.fingerprint)
            == result
        )
        assert (
            candidates.read_in_transaction(db, actor, plan.id, reference, selected.fingerprint)
            == selected
        )
        assert db.scalar(select(func.count()).select_from(SharedWeekCandidateRow)) == 2
        assert (
            db.scalar(
                select(func.count()).select_from(AuditEntry).where(AuditEntry.action == ACTION)
            )
            == 2
        )
        with pytest.raises(DomainError) as unauthorized:
            candidates.read_in_transaction(
                db,
                ActorContext(actor_id=uuid4(), request_id="denied"),
                plan.id,
                reference,
                result.fingerprint,
            )
        assert unauthorized.value.code == "PERMISSION_DENIED"
    with manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(second, actor, now)
    assert not maintenance_ids()
    with manager.sessions() as db:
        with pytest.raises(DomainError) as incomplete:
            candidates.current_in_transaction(db, actor, plan.id, reference, publication.reference)
        assert incomplete.value.code == "NOT_FOUND"
        assert (
            candidates.read_in_transaction(db, actor, plan.id, reference, selected.fingerprint)
            == selected
        )
    mutations = [
        update(SharedWeekCandidateRow).values(canonical_candidate="{}"),
        delete(SharedWeekCandidateRow),
    ]
    if manager.sessions.kw["bind"].dialect.name == "postgresql":
        mutations.append(text("TRUNCATE report_shared_week_candidates"))
    for mutation in mutations:
        with pytest.raises(DBAPIError), manager.sessions.begin() as db:
            db.execute(mutation)
    with pytest.raises(RuntimeError, match="reviewed shared week candidates prevent downgrade"):
        command.downgrade(Config("alembic.ini"), "0096")


def test_confirmed_shared_publication_is_scoped_versioned_and_reversible(
    closed_shared_week, monkeypatch
):
    s = closed_shared_week
    with s.manager.sessions.begin() as db:
        db.add(
            Node(
                id="node-a",
                agent_id="agent-a",
                hostname="fixture",
                agent_version="test",
                observed_at=s.now,
                received_at=s.now,
            )
        )
        db.flush()
        db.add(AgentArchiveState(agent_id="agent-a", node_id="node-a"))
        SharedDaySealRepository(db).add(s.proof, s.actor, s.now)
    candidate = SharedWeekCandidateService(s.sources)
    prepared = s.reader.read(s.actor, s.plan.id, s.reference, s.reference)
    candidate.review(s.actor, s.plan.id, s.reference, s.reference, prepared.fingerprint)
    with s.manager.sessions() as db:
        assert (
            candidate.available_fingerprint_in_transaction(
                db, s.actor, s.plan.id, s.reference, s.reference
            )
            == prepared.fingerprint
        )
    service = ReportPublicationService(ReportCorrectionWorkService(s.sources, enabled=True))
    commands = CommandService(
        s.manager.sessions,
        (PublishReportCorrectionCommand(service),),
        confirmation_key=SecretStr("test-shared-week-key-" * 3),
        clock=s.sources.clock,
    )
    member = ActorContext(actor_id=s.member, request_id="weekly-member")
    reader = CoverageScheduleReader(
        s.manager.sessions, (s.plan.id,), clock=s.sources.clock, include_node_for_personal=True
    )

    def propose(actor, choice):
        return commands.execute(
            CommandContext(**actor.model_dump(), idempotency_key=str(uuid4())),
            CommandRequest(
                command="usage.publish_report_correction",
                scope=s.plan.calendar.scope,
                parameters=choice.model_dump(mode="json"),
            ),
        )

    def confirm(pending):
        return commands.confirm(
            s.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
        )

    action = ReportCorrectionChoice(
        plan_id=s.plan.id,
        original=s.reference,
        expected_current=None,
        action="use_shared_candidate",
        candidate_fingerprint=prepared.fingerprint,
    )
    with pytest.raises(DomainError) as denied:
        propose(member, action)
    assert denied.value.code == "PERMISSION_DENIED"
    pending = propose(s.actor, action)
    stale = propose(s.actor, action)
    with s.manager.sessions() as db:
        assert not ReportPublicationRepository(db).current(s.period.id)
    result = confirm(pending)
    assert result.state == "succeeded", result
    with pytest.raises(DomainError) as stale_error:
        confirm(stale)
    assert stale_error.value.code == "CONFLICT"
    with s.manager.sessions() as db:
        current = ReportPublicationRepository(db).current(s.period.id)
        assert current.revision == 1 and current.report == s.period.report
        assert candidate.availability_in_transaction(
            db, s.actor, s.plan.id, s.reference, current.reference
        ) == (False, None)

        assert current.shared_days[0].candidate_fingerprint == prepared.fingerprint
        version = ReportVersionRead(source="published", reference=current.reference)
        assert reviewed_shared_detail_ids_in_transaction(db, s.plan, s.period, now=s.now) == {
            s.reviewed.request.id
        }

        def report(actor, mode, exact=None):
            return reader.report_in_transaction(
                db, actor, s.period.id, node_id="node-a", mode=mode, version=exact
            )

        assert report(s.actor, "node").verified_usage_microseconds == 12_000_000
        own = report(member, "mine")
        assert own.verified_usage_microseconds == 15_000_000
        assert all(row.credited_owner_ids == (s.member,) for row in own.durations)
        assert (
            report(member, "mine", ReportVersionRead(source="original")).verified_usage_microseconds
            == 0
        )
        with pytest.raises(DomainError) as denied:
            report(member, "node", version)
        assert denied.value.code == "PERMISSION_DENIED"
        days = reader.daily_usage_in_transaction(
            db, member, s.period.id, node_id="node-a", mode="mine", include_gpus=True
        )
        assert sum(days.days[2].gpu_microseconds.values()) == 15_000_000
        assert "gpu_microseconds" not in days.model_dump_json()
        device_days = reader.daily_usage_in_transaction(
            db, s.actor, s.period.id, node_id="node-a", mode="node", include_gpus=True
        )
        assert sum(device_days.days[2].gpu_microseconds.values()) == 12_000_000
        own_day = selected_personal_day(
            reader, db, member, "node-a", s.proof.original_cells[0].start_at.date()
        )
        node_day = selected_node_day(reader, db, s.actor, "node-a", own_day.day)
        assert own_day.summary.verified_usage_microseconds == 15_000_000
        assert all(row.credited_owner_ids == (s.member,) for row in own_day.summary.durations)
        assert node_day.summary.verified_usage_microseconds == 12_000_000
        assert {r.owner_id: r.recorded_microseconds for r in node_day.summary.owner_usage} == {
            daily.A: 12_000_000,
            s.member: 15_000_000,
        }
        assert days.days[2].verified_usage_microseconds == 15_000_000
        assert all(d.verified_usage_microseconds == 0 for i, d in enumerate(days.days) if i != 2)

    def forbid_retired_detail(*args):
        pytest.fail("A shared re-review of unchanged daily sources reopened retired intervals")

    monkeypatch.setattr(UsageWindowRepository, "get", forbid_retired_detail)
    rebased = s.reader.read(s.actor, s.plan.id, s.reference, current.reference)
    candidate.review(s.actor, s.plan.id, s.reference, current.reference, rebased.fingerprint)
    with s.manager.sessions() as db:
        assert (
            candidate.available_fingerprint_in_transaction(
                db, s.actor, s.plan.id, s.reference, current.reference
            )
            is None
        )
        repeat = action.model_copy(
            update={
                "expected_current": current.reference,
                "candidate_fingerprint": rebased.fingerprint,
            }
        )
        with pytest.raises(DomainError) as duplicate:
            service.preview_in_transaction(db, s.actor, repeat)
        assert duplicate.value.code == "CONFLICT"
    with s.manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(s.second, s.actor, s.now)
        assert not reviewed_shared_detail_ids_in_transaction(db, s.plan, s.period, now=s.now)
        assert candidate.availability_in_transaction(
            db, s.actor, s.plan.id, s.reference, current.reference
        ) == (True, None)
    restore = ReportCorrectionChoice(
        plan_id=s.plan.id,
        original=s.reference,
        expected_current=current.reference,
        action="use_original_day",
        day=s.proof.original_cells[0].start_at.date(),
    )
    assert confirm(propose(s.actor, restore)).state == "succeeded"
    with s.manager.sessions() as db:
        assert (
            reader.report_in_transaction(
                db, member, s.period.id, node_id="node-a", mode="mine"
            ).verified_usage_microseconds
            == 0
        )
        assert (
            reader.report_in_transaction(
                db, member, s.period.id, node_id="node-a", mode="mine", version=version
            ).verified_usage_microseconds
            == 15_000_000
        )


def seed_ready_ordinary_day(s):
    command_id = uuid4()
    work_id = uuid5(command_id, "aris.nova.report-correction-work")
    revision_id = uuid5(work_id, "daily-revision")
    day = s.period.report.days[2]
    target = revision_coverage_target(s.plan, s.period, day.day, revision_id)
    saved = with_snapshot_id(s.newer["selected"], target.snapshot_id)
    updated = daily.selection(saved)["rollup"]
    seven = list(s.samples)
    seven[2] = updated
    verified = daily.hashed(
        VerifiedDailyCoverageRevision.model_construct(
            original_report_id=s.period.id,
            original_report_fingerprint=s.period.fingerprint,
            revision_id=revision_id,
            day=day.day,
            candidate=weekly_from_daily(s.query, tuple(seven)),
            checked_at=s.now,
        )
    )
    request = daily.hashed(
        ReportCorrectionRequest.model_construct(
            id=work_id,
            namespace=s.sources.namespace,
            plan_id=s.plan.id,
            definition_fingerprint=s.plan.fingerprint,
            node_id="node-a",
            original=s.reference,
            baseline_day=ReportVersionReference(
                id=day.snapshot_id, fingerprint=day.snapshot_fingerprint
            ),
            expected_publication=None,
            day=day.day,
            revision_id=revision_id,
            prepared_by=s.admin,
            command_id=command_id,
            request_id=s.actor.request_id,
        )
    )
    work = ReportCorrectionWork(
        request=request,
        state="ready",
        stage="complete",
        created_at=s.now,
        updated_at=s.now,
        available_at=None,
        attempts=1,
        consecutive_failures=0,
        steps=3,
        verified_fingerprint=verified.fingerprint,
        candidate_fingerprint=verified.candidate.fingerprint,
    )
    with s.manager.sessions.begin() as db:
        db.add(
            CommandRecord(
                id=str(command_id),
                actor_id=str(s.admin),
                key_sha256="1" * 64,
                command_type="usage.prepare_report_correction",
                scope_type="node",
                scope_id="node-a",
                fingerprint="2" * 64,
                request_id=s.actor.request_id,
                parameters={},
                state="succeeded",
                created_at=s.now,
                completed_at=s.now,
            )
        )
        db.flush()
        event(db, saved.event_id, s.now)
        UsageWindowRepository(db).append(saved)
        DailyUsageRollupRepository(db).insert(updated)
        CoverageScheduleRepository(db).add_verified_revision(verified)
        ReportCorrectionWorkRepository(db).insert(work)
    return work


def test_same_day_ordinary_and_shared_usage_both_reach_published_history(
    closed_shared_week, monkeypatch
):
    s = closed_shared_week
    monkeypatch.setattr(daily, "START", s.reviewed.window.query.start_at)
    monkeypatch.setattr(daily, "END", s.reviewed.window.query.end_at)
    work = seed_ready_ordinary_day(s)
    with s.manager.sessions.begin() as db:
        db.add(
            Node(
                id="node-a",
                agent_id="agent-a",
                hostname="fixture",
                agent_version="test",
                observed_at=s.now,
                received_at=s.now,
            )
        )
        db.flush()
        db.add(AgentArchiveState(agent_id="agent-a", node_id="node-a"))
        SharedDaySealRepository(db).add(s.proof, s.actor, s.now)
    candidate = SharedWeekCandidateService(s.sources)
    service = ReportPublicationService(ReportCorrectionWorkService(s.sources, enabled=True))
    commands = CommandService(
        s.manager.sessions,
        (PublishReportCorrectionCommand(service),),
        confirmation_key=SecretStr("test-same-day-correction-key" * 2),
        clock=s.sources.clock,
    )
    # The fixture supplies a ready ordinary day and models the absence of further arrivals.
    monkeypatch.setattr(
        s.sources, "day_source", lambda *args, **kwargs: SimpleNamespace(changed=False)
    )

    def publish(current, action, **params):
        choice = ReportCorrectionChoice(
            plan_id=s.plan.id,
            original=s.reference,
            expected_current=current.reference if current else None,
            action=action,
            **params,
        )
        pending = commands.execute(
            CommandContext(**s.actor.model_dump(), idempotency_key=str(uuid4())),
            CommandRequest(
                command="usage.publish_report_correction",
                scope=s.plan.calendar.scope,
                parameters=choice.model_dump(mode="json"),
            ),
        )
        assert (
            commands.confirm(
                s.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
            ).state
            == "succeeded"
        )
        with s.manager.sessions() as db:
            return ReportPublicationRepository(db).current(s.period.id)

    def reviewed(current):
        ref = current.reference if current else s.reference
        value = s.reader.read(s.actor, s.plan.id, s.reference, ref)
        return candidate.review(s.actor, s.plan.id, s.reference, ref, value.fingerprint)

    first = publish(None, "use_shared_candidate", candidate_fingerprint=reviewed(None).fingerprint)
    ordinary = dict(
        day=work.request.day,
        work_id=work.request.id,
        expected_verified_fingerprint=work.verified_fingerprint,
    )
    with pytest.raises(DomainError) as collision:
        publish(first, "use_revision", **ordinary)
    assert collision.value.code == "REPORT_SHARED_DAY_CONFLICT"
    original = publish(first, "use_original_day", day=work.request.day)
    normal = publish(original, "use_revision", **ordinary)
    merged = publish(
        normal, "use_shared_candidate", candidate_fingerprint=reviewed(normal).fingerprint
    )
    assert merged.selected_days == normal.selected_days
    assert merged.shared_days[0].source == normal.report.days[2]
    assert merged.report.recorded_microseconds == normal.report.recorded_microseconds == 10_000_000
    reader = CoverageScheduleReader(
        s.manager.sessions, (s.plan.id,), clock=s.sources.clock, include_node_for_personal=True
    )
    with s.manager.sessions() as db:

        def exact(version):
            return reader.report_in_transaction(
                db,
                s.actor,
                s.period.id,
                node_id="node-a",
                mode="node",
                version=ReportVersionRead(source="published", reference=version.reference),
                include_owner_usage=True,
            )

        assert [
            exact(v).verified_usage_microseconds for v in (first, original, normal, merged)
        ] == [12_000_000, 0, 10_000_000, 22_000_000]
        assert {r.owner_id: r.recorded_microseconds for r in exact(merged).owner_usage} == {
            daily.A: 12_000_000,
            s.member: 15_000_000,
            daily.C: 10_000_000,
        }
