import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.apps.composition.report_corrections import ReportCorrectionCoordinator
from aris.apps.composition.weekly_retention import preview_week_retention
from aris.apps.ops.weekly_coverage import WeeklyCoverageConfig, run_tick
from aris.apps.worker.report_corrections import ReportCorrectionRunner
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.commands.schemas import ActorContext, CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.interfaces.members.report_corrections import CORRECTION_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.web_paths import PUBLIC_PATHS
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.nova import report_correction_maintenance as maintenance
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.report_correction_commands import (
    CancelReportCorrectionCommand,
    PrepareReportCorrectionCommand,
    PublishReportCorrectionCommand,
)
from aris.modules.nova.report_correction_maintenance import report_correction_maintenance
from aris.modules.nova.report_correction_models import ReportCorrectionWorkRow, ReportPublicationRow
from aris.modules.nova.report_correction_repo import (
    ReportPublicationRepository,
)
from aris.modules.nova.report_correction_schemas import (
    CORRECT_REPORTS_PERMISSION,
    CancelReportCorrection,
    PrepareReportCorrection,
    ReportCorrectionChoice,
    ReportVersionReference,
)
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.report_publication_service import ReportPublicationService
from aris.modules.nova.report_selection import ReportVersionRead
from aris.modules.vega.models import AgentMessage
from tests.test_administration import NAMESPACE
from tests.test_historical_usage_facts import owner, ownership
from tests.test_resource_telemetry import put, resource_batch
from tests.test_weekly_coverage_schedule import (
    CONTEXT,
    admin_state,
    derivations,
    history_state,
    ledger,
    partition_recording,
    setup,
)

__all__ = ["admin_state", "derivations", "history_state", "ledger", "partition_recording"]


@pytest.fixture
def corrections(partition_recording, settings):
    schedules, config, old, clock, graph = setup(partition_recording, settings)
    definition = CoverageScheduleDefinition.model_validate(
        {**old.model_dump(mode="json"), "daily_rollups": True}
    )
    config = config.model_copy(update={"plans": (definition,)})
    for _ in range(64):
        result = run_tick(config, schedules)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "daily_report_saved":
            break
    else:
        pytest.fail("Original report did not finish")
    original = schedules.verify_daily_week(CONTEXT, definition, definition.calendar.first_week)
    actor = ActorContext(actor_id=definition.calendar.owner_id, request_id="report-correction-test")
    role, permission, binding = (str(uuid4()) for _ in range(3))
    with schedules.sessions.begin() as db:
        db.add(Role(id=role, name="report-corrector-" + str(uuid4())))
        db.add(Permission(id=permission, name=CORRECT_REPORTS_PERMISSION))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(
                id=binding,
                user_id=str(actor.actor_id),
                role_id=role,
                scope_type="node",
                scope_id="node-a",
            )
        )
    sources = ReportCorrectionSources(
        schedules.sessions, NAMESPACE, (definition,), clock=schedules.clock
    )
    work = ReportCorrectionWorkService(sources, enabled=True)
    publication = ReportPublicationService(work)
    commands = CommandService(
        schedules.sessions,
        (
            PrepareReportCorrectionCommand(work),
            PublishReportCorrectionCommand(publication),
            CancelReportCorrectionCommand(work),
        ),
        confirmation_key=SecretStr("report-correction-test-key-" * 2),
        clock=schedules.clock,
    )
    state = SimpleNamespace(
        schedules=schedules,
        definition=definition,
        original=original,
        actor=actor,
        clock=clock,
        graph=graph,
        work=work,
        publication=publication,
        commands=commands,
        binding=binding,
        source=partition_recording,
        current=None,
    )
    return state


def prepare(state, day):
    value = PrepareReportCorrection(
        plan_id=state.definition.id,
        original=ReportVersionReference(
            id=state.original.id, fingerprint=state.original.fingerprint
        ),
        day=day,
        expected_current=state.current.reference if state.current else None,
    )
    return state.commands.execute(
        CommandContext(**state.actor.model_dump(), idempotency_key=str(uuid4())),
        CommandRequest(
            command="usage.prepare_report_correction",
            scope=state.definition.calendar.scope,
            parameters=value.model_dump(mode="json"),
        ),
    )


def add_usage(state, day, *, offset=0):
    evening = state.original.report.start_at + timedelta(
        days=(day - state.original.week).days, hours=19, minutes=offset
    )
    with state.schedules.sessions() as db:
        last = db.scalar(select(func.max(AgentMessage.seq)))
    for index in range(4):
        sample = resource_batch(
            seq=last + index + 1, observed_at=evening + timedelta(seconds=15 * index)
        )
        if index < 3:
            ownership(sample, [owner(username="linux-user")])
        else:
            sample["resources"]["compute"].update(reported_processes=0, gpus=[])
        response = put(state.source[2][4], sample)
        assert response.status_code == 200, response.json()
    state.clock["now"] = max(
        state.clock["now"], datetime.now(state.clock["now"].tzinfo)
    ) + timedelta(seconds=1)
    for _ in range(8):
        assert not state.graph.run_once()["failures"]


def ready(state, id):
    # Construct a new coordinator on each step to exercise process-independent progress.
    for _ in range(32):
        result = ReportCorrectionCoordinator(
            state.work, prefix_proofs_per_tick=8, transaction_timeout_ms=30000
        ).run_once()
        assert not result.get("error_code"), result
        with state.schedules.sessions() as db:
            work = state.work.inspect_in_transaction(db, state.actor, UUID(id))
        if work.state == "ready":
            assert state.work.next_due() is None
            return work
    pytest.fail("Report correction did not finish")


def publish(state, action, *, work=None, day=None, expected=None):
    choice = ReportCorrectionChoice(
        plan_id=state.definition.id,
        original=ReportVersionReference(
            id=state.original.id, fingerprint=state.original.fingerprint
        ),
        expected_current=state.current.reference
        if expected is None and state.current
        else expected,
        action=action,
        day=work.request.day if work else day,
        work_id=work.request.id if work else None,
        expected_verified_fingerprint=work.verified_fingerprint if work else None,
    )
    pending = state.commands.execute(
        CommandContext(**state.actor.model_dump(), idempotency_key=str(uuid4())),
        CommandRequest(
            command="usage.publish_report_correction",
            scope=state.definition.calendar.scope,
            parameters=choice.model_dump(mode="json"),
        ),
    )
    result = state.commands.confirm(
        state.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
    )
    assert result.state == "succeeded"
    with state.schedules.sessions() as db:
        state.current = ReportPublicationRepository(db).current(state.original.id)
    return state.current


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"), reason="PostgreSQL concurrent report publication"
)
def test_cleanup_reads_one_report_when_a_revision_is_published_between_checks(
    corrections, monkeypatch
):
    p = corrections
    add_usage(p, p.original.week)
    work = ready(p, prepare(p, p.original.week).result["work_id"])
    read_inventory = maintenance.report_correction_maintenance_in_transaction

    def publish_before_read(*args, **kwargs):
        publish(p, "use_revision", work=work)
        return read_inventory(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(
            maintenance, "report_correction_maintenance_in_transaction", publish_before_read
        )
        review, prior = maintenance.review_week_maintenance_sources(
            p.schedules, p.definition, p.original.week
        )
    assert review.report_fingerprint == prior.original.fingerprint == p.original.fingerprint
    assert prior.publication is None and prior.report == p.original.report
    _, current = maintenance.review_week_maintenance_sources(
        p.schedules, p.definition, p.original.week
    )
    assert current.publication == p.current.reference and current.revised_days == {p.original.week}


def test_preparation_and_confirmed_multi_day_publication_keep_original_and_usage_ledger(
    corrections,
):
    p = corrections
    reader = CoverageScheduleReader(
        p.schedules.sessions,
        (p.definition.id,),
        clock=p.schedules.clock,
        include_node_for_personal=True,
    )

    def read(version=None):
        with p.schedules.sessions() as db:
            return reader.report_in_transaction(
                db, p.actor, p.original.id, node_id="node-a", mode="node", version=version
            )

    original_view = read(ReportVersionRead(source="original"))
    unchanged = prepare(p, p.original.week)
    assert unchanged.result["state"] == "no_changes"
    assert prepare(p, p.original.week).result["work_id"] == unchanged.result["work_id"]
    add_usage(p, p.original.week)
    prepared = prepare(p, p.original.week)
    assert prepared.result["state"] == "pending"
    queued_retention = preview_week_retention(p.schedules, p.definition, p.original.week)
    assert queued_retention.pending_corrections == 1
    assert "report_corrections_in_progress" in queued_retention.blockers
    assert prepare(p, p.original.week).result["work_id"] == prepared.result["work_id"]
    first = ready(p, prepared.result["work_id"])
    with p.schedules.sessions() as db:
        ledger_head = UsageLedgerRepository(db).head("node-a")
        assert ReportPublicationRepository(db).current(p.original.id) is None
    source_changes = []
    p.work.sources.source_changed = lambda db, plan, week, fingerprint, change: (
        source_changes.append((plan.id, week, fingerprint, change))
    )
    selected = publish(p, "use_revision", work=first)
    assert source_changes == [
        (p.definition.id, p.original.week, p.original.fingerprint, "selection")
    ]
    assert selected.revision == 1 and len(selected.selected_days) == 1
    retained = preview_week_retention(p.schedules, p.definition, p.original.week)
    assert retained.pending_corrections == 0 and retained.revised_days == (p.original.week,)
    assert retained.report_publication == selected.reference
    assert "packets_outside_daily_freeze" not in retained.blockers
    assert retained.observations.late_arrivals > 0
    assert "late_arrivals_need_review" not in retained.blockers
    assert retained.payload_received_before > retained.end_at
    first_view = read()
    assert first_view.version.reference == selected.reference
    assert first_view.verified_usage_microseconds == selected.report.verified_usage_microseconds
    assert (
        selected.report.recorded_microseconds
        == p.original.report.recorded_microseconds + 30_000_000
    )
    first_day = selected.report.days[0]
    second_day = p.original.week + timedelta(days=1)
    add_usage(p, second_day)
    second = ready(p, prepare(p, second_day).result["work_id"])
    with p.schedules.sessions() as db:
        ledger_head = UsageLedgerRepository(db).head("node-a")
    selected = publish(p, "use_revision", work=second)
    assert selected.revision == 2 and len(selected.selected_days) == 2
    assert selected.report.days[0] == first_day
    assert read(first_view.version) == first_view
    assert (
        selected.report.recorded_microseconds
        == p.original.report.recorded_microseconds + 60_000_000
    )
    selected = publish(p, "use_original_day", day=second_day)
    assert selected.revision == 3 and selected.report.days[0] == first_day
    reverted = preview_week_retention(p.schedules, p.definition, p.original.week)
    assert "packets_outside_daily_freeze" in reverted.blockers
    assert "late_arrivals_need_review" in reverted.blockers
    selected = publish(p, "use_original_week")
    assert selected.revision == 4 and not selected.selected_days
    assert selected.report == p.original.report
    inventory = report_correction_maintenance(p.schedules, p.definition, p.original.week)
    assert len(inventory.candidates) == 2
    assert len(inventory.day_targets(p.definition, p.original)) == 9
    assert read(ReportVersionRead(source="original")) == original_view
    assert p.schedules.verify_daily_week(CONTEXT, p.definition, p.original.week) == p.original
    with p.schedules.sessions() as db:
        assert UsageLedgerRepository(db).head("node-a") == ledger_head
        assert len(ReportPublicationRepository(db).page(p.original.id, None, 10)) == 4
    for statement in (
        update(ReportPublicationRow).values(revision=99),
        delete(ReportPublicationRow),
        update(ReportCorrectionWorkRow).values(request_fingerprint="f" * 64),
    ):
        with pytest.raises(DBAPIError), p.schedules.sessions.begin() as db:
            db.execute(statement)
    with p.schedules.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == p.binding))
    with pytest.raises(DomainError) as denied:
        prepare(p, second_day)
    assert denied.value.code == "PERMISSION_DENIED"


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"), reason="PostgreSQL report publication CAS"
)
def test_concurrent_confirmations_publish_one_exact_report_version(corrections):
    p = corrections
    add_usage(p, p.original.week)
    work = ready(p, prepare(p, p.original.week).result["work_id"])
    choice = ReportCorrectionChoice(
        plan_id=p.definition.id,
        original=ReportVersionReference(id=p.original.id, fingerprint=p.original.fingerprint),
        expected_current=None,
        action="use_revision",
        day=work.request.day,
        work_id=work.request.id,
        expected_verified_fingerprint=work.verified_fingerprint,
    )
    pending = [
        p.commands.execute(
            CommandContext(**p.actor.model_dump(), idempotency_key=str(uuid4())),
            CommandRequest(
                command="usage.publish_report_correction",
                scope=p.definition.calendar.scope,
                parameters=choice.model_dump(mode="json"),
            ),
        )
        for _ in range(2)
    ]

    def confirm(value):
        try:
            return p.commands.confirm(
                p.actor, ConfirmCommand(command_id=value.command_id, proof=value.proof)
            ).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, pending)) == ["CONFLICT", "succeeded"]
    with p.schedules.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ReportPublicationRow)) == 1


def test_preparation_lease_recovery_finite_retry_and_stale_publication(corrections):
    p = corrections
    add_usage(p, p.original.week)
    outcome = prepare(p, p.original.week)
    claimed = p.work.claim()
    assert claimed is not None and p.work.claim() is None
    p.clock["now"] = claimed.lease_expires_at
    replacement = p.work.claim()
    assert replacement.request == claimed.request and replacement.lease_token != claimed.lease_token
    with pytest.raises(DomainError) as stale:
        p.work.finish(claimed)
    assert stale.value.code == "CONFLICT"
    for failure in range(3):
        failed = p.work.fail(replacement, DomainError("RETRYABLE_DATABASE_ERROR", "fixture", 503))
        assert failed.consecutive_failures == failure + 1
        if failure < 2:
            assert failed.state == "pending" and p.work.claim() is None
            p.clock["now"] = failed.available_at
            replacement = p.work.claim()
    assert failed.state == "failed" and p.work.next_due() is None
    assert outcome.result["work_id"] == str(failed.request.id)
    revised = ready(p, prepare(p, p.original.week).result["work_id"])
    assert revised.request.id == failed.request.id
    add_usage(p, p.original.week, offset=10)
    with pytest.raises(DomainError) as changed:
        publish(p, "use_revision", work=revised)
    assert changed.value.code == "REPORT_SOURCE_CHANGED"
    with p.schedules.sessions() as db:
        assert ReportPublicationRepository(db).current(p.original.id) is None


def test_failed_preparation_stop_is_confirmed_atomic_and_rejects_stale_work(
    corrections, monkeypatch
):
    from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
    from aris.modules.nova.daily_coverage_calendar import revision_coverage_target
    from aris.modules.nova.report_correction_repo import ReportCorrectionWorkRepository

    p = corrections
    add_usage(p, p.original.week)
    prepare(p, p.original.week)
    failed = p.work.fail(p.work.claim(), DomainError("SOURCE_UNAVAILABLE", "fixture failure", 409))

    def proposal(work):
        return p.commands.execute(
            CommandContext(**p.actor.model_dump(), idempotency_key=str(uuid4())),
            CommandRequest(
                command="usage.cancel_report_correction",
                scope=p.definition.calendar.scope,
                parameters=CancelReportCorrection(
                    plan_id=p.definition.id,
                    original=work.request.original,
                    work_id=work.request.id,
                    expected_work_fingerprint=work.state_fingerprint,
                ).model_dump(mode="json"),
            ),
        )

    old = proposal(failed)
    assert old.state == "awaiting_confirmation"
    # Reusing the failed work changes its state fingerprint; old consent is not current consent.
    prepare(p, p.original.week)
    with pytest.raises(DomainError) as changed:
        p.commands.confirm(p.actor, ConfirmCommand(command_id=old.command_id, proof=old.proof))
    assert changed.value.code == "CONFLICT"
    failed = p.work.fail(p.work.claim(), DomainError("SOURCE_UNAVAILABLE", "fixture failure", 409))
    target = revision_coverage_target(
        p.definition, p.original, failed.request.day, failed.request.revision_id
    )
    pending = proposal(failed)
    with monkeypatch.context() as patch:
        patch.setattr(ReportCorrectionWorkRepository, "replace", lambda *args, **kwargs: False)
        with pytest.raises(DomainError) as rollback:
            p.commands.confirm(
                p.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
            )
        assert rollback.value.code == "CONFLICT"
    with p.schedules.sessions() as db:
        assert BuildLifecycleRepository(db).abandoned(target.plan_id) is None
        assert p.work.inspect_in_transaction(db, p.actor, failed.request.id) == failed
    pending = proposal(failed)
    result = p.commands.confirm(
        p.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
    )
    assert result.state == "succeeded" and result.result["state"] == "cancelled"
    assert (
        p.commands.confirm(
            p.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
        ).result
        == result.result
    )
    with p.schedules.sessions() as db:
        stopped = p.work.inspect_in_transaction(db, p.actor, failed.request.id)
        assert (
            stopped.state == "cancelled"
            and BuildLifecycleRepository(db).abandoned(target.plan_id) is not None
        )
        assert ReportPublicationRepository(db).current(p.original.id) is None
    assert p.work.next_due() is None
    fresh = prepare(p, p.original.week)
    assert fresh.result["work_id"] != str(failed.request.id)


@contextmanager
def report_portal(corrections, settings):
    p = corrections
    with p.schedules.sessions() as db:
        identity = db.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == str(p.actor.actor_id),
                ExternalIdentity.namespace == NAMESPACE.namespace,
            )
        )
        member = identity.external_id
    credential = "fixture-report-correction-browser-credential-12345"
    config = MemberRuntimeConfig(
        namespace=NAMESPACE,
        node_ids=("node-a",),
        origin="http://testserver",
        user_tokens=(
            {
                "subject": {
                    "provider": "slack",
                    "namespace": NAMESPACE.namespace,
                    "external_id": member,
                },
                "token": credential,
            },
        ),
        confirmation_key="fixture-report-correction-browser-confirmation-12345",
        coverage_plan_ids=(p.definition.id,),
        report_correction_plans=(p.definition,),
        personal_node_snapshots=True,
        worker_limits={
            "lock_timeout_ms": 500,
            "statement_timeout_ms": 3000,
            "transaction_timeout_ms": 12000,
            "lease_seconds": 30,
            "max_attempts": 3,
            "retry_base_seconds": 1,
        },
    )
    slack = SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id="")
    graph = build_member_components(
        p.schedules.sessions, settings, slack, config, clock=p.schedules.clock
    )
    app = create_app(
        settings,
        slack,
        user_commands=graph.portal.commands,
        usage_history=graph.portal.usage,
        member_portal=graph.portal,
        member_paths=PUBLIC_PATHS,
    )
    with TestClient(app) as client:
        assert (
            client.post(
                "/account/login",
                json={"credential": credential, "remember": False},
                headers={"Origin": config.origin},
            ).status_code
            == 200
        )
        session = client.get("/account/session").json()
        assert session["report_correction_nodes"] == ["node-a"]
        headers = {"Origin": config.origin, "X-CSRF-Token": session["csrf_token"]}
        yield client, headers, graph


def test_portal_prepares_and_confirms_on_existing_public_paths(corrections, settings):
    p = corrections
    with report_portal(p, settings) as (client, headers, graph):
        base = {
            "plan_id": str(p.definition.id),
            "original": {"id": str(p.original.id), "fingerprint": p.original.fingerprint},
        }

        def read(action, query):
            response = client.post(
                "/account/general",
                json={"action": action, "query": query},
                headers={**headers, "Accept": CORRECTION_MEDIA_TYPE},
            )
            assert response.status_code == 200, response.text
            return response.json()

        initial = read("status", base)
        assert initial["current"] is None and initial["works"] == []
        changes = read("ledger_changes", {**base, "selected": base["original"]})
        assert changes["changed_days"] == []
        assert changes["checked_days"] == initial["days"]
        add_usage(p, p.original.week)
        changes = read("ledger_changes", {**base, "selected": base["original"]})
        assert changes["changed_days"] == [p.original.week.isoformat()]
        for invalid in (
            {"owner_id": str(p.actor.actor_id)},
            {"selected": {"id": str(uuid4()), "fingerprint": "f" * 64}},
        ):
            response = client.post(
                "/account/general",
                json={
                    "action": "ledger_changes",
                    "query": {**base, "selected": base["original"], **invalid},
                },
                headers={**headers, "Accept": CORRECTION_MEDIA_TYPE},
            )
            assert response.status_code == (422 if "owner_id" in invalid else 409)
        prepared = read(
            "prepare", {**base, "day": p.original.week.isoformat(), "expected_current": None}
        )
        response = client.post(
            "/requests",
            json={"command": prepared["command"], "parameters": prepared["parameters"]},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 202, response.text
        id = response.json()["outcome"]["command_id"]
        assert graph.worker.run_once().state == "succeeded"
        result = client.get("/requests/" + id + "/review").json()["outcome"]
        work = ready(p, result["result"]["work_id"])
        current = read("status", base)
        assert current["works"][0]["state"] == "ready"
        assert current["works"][0]["selected"] is False
        assert "durations" not in current["works"][0]
        publish = read(
            "prepare_publication",
            {
                **base,
                "expected_current": None,
                "action": "use_revision",
                "day": p.original.week.isoformat(),
                "work_id": str(work.request.id),
                "expected_verified_fingerprint": work.verified_fingerprint,
            },
        )
        response = client.post(
            "/requests",
            json={"command": publish["command"], "parameters": publish["parameters"]},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 202, response.text
        pending = response.json()["outcome"]
        assert pending["state"] == "awaiting_confirmation"
        assert (
            client.post(
                "/requests/" + pending["command_id"] + "/confirm",
                json={"proof": pending["proof"]},
                headers={**headers, "Idempotency-Key": str(uuid4())},
            ).status_code
            == 202
        )
        assert graph.worker.run_once().state == "succeeded"
        final = read("status", base)
        assert final["current"]["revision"] == 1 and len(final["history"]) == 1
        assert final["works"][0]["id"] == current["works"][0]["id"]
        assert final["works"][0]["selected"] is True
        with p.schedules.sessions.begin() as db:
            db.execute(delete(RoleBinding).where(RoleBinding.id == p.binding))
        denied = client.post(
            "/account/general",
            json={"action": "status", "query": base},
            headers={**headers, "Accept": CORRECTION_MEDIA_TYPE},
        )
        assert denied.status_code == 403


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"), reason="PostgreSQL commit wakeups"
)
def test_native_correction_worker_sleeps_without_queue_and_wakes_on_commit(corrections, settings):
    p = corrections
    current = p.definition.model_copy(
        update={
            "calendar": p.definition.calendar.model_copy(
                update={
                    "first_week": p.definition.calendar.first_week + timedelta(days=7),
                    "namespace": p.definition.calendar.namespace + "-current",
                }
            )
        }
    )
    configured = WeeklyCoverageConfig(
        enabled=True,
        database_url=settings.database_url,
        plans=(current,),
        report_correction_namespace=NAMESPACE,
        report_correction_plans=(p.definition, current),
    )
    assert configured.plans == (current,)
    assert tuple(plan.id for plan in configured.report_correction_plans) == (
        p.definition.id,
        current.id,
    )
    idle, complete, stopping = Event(), Event(), Event()

    class ObservedWait(Event):
        def wait(self, timeout=None):
            if timeout is None:
                idle.set()
            return super().wait(timeout)

    runner = ReportCorrectionRunner(
        ReportCorrectionCoordinator(p.work, prefix_proofs_per_tick=8, transaction_timeout_ms=30000),
        settings.database_url,
    )
    runner.wakeup = ObservedWait()
    reports = []

    def emit(value):
        reports.append(value)
        if value.get("work_id") and value["state"] in {"ready", "failed"}:
            complete.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(runner.run, stopping.is_set, emit)
        try:
            assert idle.wait(5), "empty queue must use an indefinite event wait"
            add_usage(p, p.original.week)
            outcome = prepare(p, p.original.week)
            assert complete.wait(15), reports
            assert any(
                value.get("state") == "ready" and value.get("work_id") == outcome.result["work_id"]
                for value in reports
            )
        finally:
            stopping.set()
            runner.notify()
        running.result(timeout=8)
    assert p.work.next_due() is None
