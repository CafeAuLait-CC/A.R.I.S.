from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4, uuid5

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import Permission, Role, RolePermission
from aris.core.access.schemas import AccessScope
from aris.core.audit import AuditEntry
from aris.core.commands.models import CommandRecord
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.weekly_from_daily import WeeklyFromDailyQuery, weekly_from_daily
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    CoverageScheduleStatus,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.report_calendar import WeeklyReportPlan
from aris.modules.nova.report_correction_models import SharedWeekCandidateRow
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import (
    ReportCorrectionChoice,
    ReportVersionReference,
    SelectedReportDay,
    StoredReportPublication,
)
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.shared_week_candidate_repo import ACTION
from aris.modules.nova.shared_week_candidates import (
    SharedWeekCandidateService,
    reviewed_shared_detail_ids_in_transaction,
)
from aris.modules.nova.shared_week_reader import SharedWeekRevisionReader
from tests import test_shared_day_revision as daily
from tests.test_member_portal_core import members as members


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


def test_reader_revises_only_audited_days_of_the_current_closed_week(members, monkeypatch):
    manager, admin, _, _ = members
    monday = daily.START - timedelta(days=daily.START.weekday())
    now = monday + timedelta(days=8)
    week = monday.date()
    samples = []
    for i in range(7):
        start = monday + timedelta(days=i)
        monkeypatch.setattr(daily, "START", start)
        monkeypatch.setattr(daily, "END", start + timedelta(days=1))
        saved = daily.snapshot()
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
    plan = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="test",
            report_type="usage.node",
            owner_id=admin,
            scope=AccessScope(type="node", id="node-a"),
            timezone="UTC",
            first_week=week,
        ),
        configuration=reviewed.window.configuration,
        daily_rollups=True,
    )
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
