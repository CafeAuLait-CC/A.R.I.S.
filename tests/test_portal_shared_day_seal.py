"""Save a shared day through the public portal using archived compute reports and a closed week."""

from datetime import timedelta
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.core.access.schemas import AccessScope
from aris.core.audit import AuditEntry
from aris.core.commands.schemas import ActorContext
from aris.core.scheduler.schemas import SchedulerContext
from aris.interfaces.members.report_corrections import CORRECTION_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.web_paths import PUBLIC_PATHS
from aris.modules.lyra.models import SharedDaySealedCellRow, SharedDaySealRow
from aris.modules.lyra.shared_day_evidence import SharedDayEvidenceRequest
from aris.modules.lyra.shared_day_seal import SharedDaySealRequest, SharedDaySealService
from aris.modules.lyra.week_retention_work_schemas import (
    RetentionStatusBinding,
    RetentionStep,
    WeekRetentionRequest,
)
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.lyra.weekly_from_daily import DailyWindowReference, WeeklyFromDailyReader
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import WeeklyReportPlan
from aris.modules.nova.report_correction_models import SharedWeekCandidateRow
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from tests.test_administration import NOW
from tests.test_administration import admin_state as admin_state
from tests.test_mapping_history import history_state as history_state
from tests.test_member_portal_core import ADMIN_TOKEN, MEMBER_TOKEN
from tests.test_shared_day_evidence import capture_archived_shared_day
from tests.test_trace_consumer import CONTEXT


def test_portal_saves_real_shared_sources_only_after_signed_approval(
    history_state, client, settings
):
    identities, sessions, _, admin, users, _, _ = history_state
    windows, source_day, _, now = capture_archived_shared_day(history_state, client, 1)
    week = NOW.date()
    plan = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="portal-seal-fixture",
            report_type="usage.node",
            owner_id=admin,
            scope=AccessScope(type="node", id="node-a"),
            timezone="UTC",
            first_week=week,
        ),
        configuration=source_day.window.configuration,
        daily_rollups=True,
    )
    actor = ActorContext(actor_id=admin, request_id="capture-fixture-week")
    daily = WeeklyFromDailyReader(UsageWindowReader(sessions, clock=now))
    for target in daily_coverage_targets(plan, week):
        day = windows.capture(
            CONTEXT,
            source_day.request.model_copy(update={"id": target.snapshot_id, "query": target.query}),
        ).snapshot
        daily.save_day(
            actor,
            target.query,
            DailyWindowReference(
                snapshot_id=target.snapshot_id, snapshot_fingerprint=day.fingerprint
            ),
        )
    scheduler = CoverageScheduleService(sessions, enabled=True, clock=now)
    context = SchedulerContext(request_id="close-week")
    scheduler.select(context, plan)
    report = scheduler.complete_daily(context, plan, week)
    original = {"id": str(report.id), "fingerprint": report.fingerprint}
    scope = {"plan_id": str(plan.id), "original": original, "selected": original, "day": str(week)}

    binding = RetentionStatusBinding(
        source={"agent_id": plan.configuration.trace.agent_id, "node_id": "node-a"},
        plan_ids=(plan.id,),
        automatic_configured=True,
    )
    retention = WeekRetentionWorkService(sessions, (plan.id,), enabled=True, clock=now)
    request = WeekRetentionRequest(
        plan_id=plan.id,
        definition_fingerprint=plan.fingerprint,
        source=binding.source,
        week=week,
        report_fingerprint=report.fingerprint,
    )
    retention.register(request)
    retention.run_once(
        lambda _: RetentionStep(
            state="waiting",
            stage="payloads",
            reason="WAITING_SHARED_SOURCE_SEAL",
            next_due_at=now() + timedelta(days=1),
        )
    )
    config = MemberRuntimeConfig(
        retention_status=(binding,),
        namespace=identities.namespace,
        node_ids=("node-a",),
        origin="http://testserver",
        user_tokens=tuple(
            {
                "subject": {**identities.namespace.model_dump(), "external_id": external},
                "token": token,
            }
            for external, token in (("UADMIN", ADMIN_TOKEN), ("UFIRST", MEMBER_TOKEN))
        ),
        confirmation_key="fixture-real-day-seal-confirmation-key-123456789",
        coverage_plan_ids=(plan.id,),
        report_correction_plans=(plan,),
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
    runtime = build_member_components(sessions, settings, slack, config, clock=now)
    app = create_app(
        settings,
        slack,
        member_portal=runtime.portal,
        member_paths=PUBLIC_PATHS,
        usage_history=runtime.portal.usage,
        user_commands=runtime.portal.commands,
    )

    def check_saved(count):
        assert (retention.exact(request.id).available_at == now()) == bool(count)
        with sessions() as db:
            assert ReportPublicationRepository(db).current(report.id) is None
            assert db.scalar(select(func.count()).select_from(SharedWeekCandidateRow)) == 0
            assert db.scalar(select(func.count()).select_from(SharedDaySealRow)) == count
            assert db.scalar(select(func.count()).select_from(SharedDaySealedCellRow)) == count
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(AuditEntry)
                    .where(AuditEntry.action == "lyra.shared_day_evidence.sealed")
                )
                == count
            )

    with TestClient(app) as portal:

        def login(token):
            portal.cookies.clear()
            response = portal.post(
                "/account/login",
                json={"credential": token, "remember": False},
                headers={"Origin": config.origin},
            )
            assert response.is_success, response.text
            return {
                "Origin": config.origin,
                "Accept": CORRECTION_MEDIA_TYPE,
                "X-CSRF-Token": portal.get("/account/session").json()["csrf_token"],
            }

        def read(action, query):
            return portal.post(
                "/account/general", json={"action": action, "query": query}, headers=headers
            )

        def submit(parameters):
            return portal.post(
                "/requests",
                json={"command": "usage.seal_shared_day", "parameters": parameters},
                headers={**headers, "Idempotency-Key": str(uuid4())},
            )

        def confirm(pending):
            return portal.post(
                f"/requests/{pending['command_id']}/confirm",
                json={"proof": pending["proof"]},
                headers={**headers, "Idempotency-Key": str(uuid4())},
            )

        headers = login(ADMIN_TOKEN)
        ranges = read("shared_day_sources", scope)
        assert ranges.is_success, ranges.text
        (located,) = ranges.json()["ranges"]
        assert (located["first_seq"], located["last_seq"], located["cell_count"]) == ("3", "9", 1)
        selection = {**scope, "first_seq": located["first_seq"], "last_seq": located["last_seq"]}
        prepared = read("prepare_shared_seal", selection)
        assert prepared.is_success, prepared.text
        offer = prepared.json()
        assert offer["command"] == "usage.seal_shared_day"
        params = offer["parameters"]
        fingerprint = params["expected_evidence_fingerprint"]
        assert params == {**selection, "expected_evidence_fingerprint": fingerprint}
        assert "45.000 GPU 秒" in " ".join(offer["lines"])
        bad_selected = {**original, "fingerprint": "a" * 64}
        assert (
            read("prepare_shared_seal", {**selection, "selected": bad_selected}).status_code == 409
        )
        headers = login(MEMBER_TOKEN)
        assert read("shared_day_sources", scope).status_code == 403
        assert read("prepare_shared_seal", selection).status_code == 403
        assert submit(params).status_code == 403
        check_saved(0)

        headers = login(ADMIN_TOKEN)
        for change in ({"selected": bad_selected}, {"expected_evidence_fingerprint": "f" * 64}):
            pending = submit({**params, **change})
            assert pending.status_code == 202, pending.text
            assert confirm(pending.json()["outcome"]).status_code == 202
            refused = runtime.worker.run_once()
            assert (refused.state, refused.code) == ("failed", "CONFLICT")
            check_saved(0)

        admitted = submit(params)
        assert admitted.status_code == 202, admitted.text
        pending = admitted.json()["outcome"]
        assert pending["state"] == "awaiting_confirmation"
        check_saved(0)
        headers = login(MEMBER_TOKEN)
        assert confirm(pending).status_code in (403, 404)
        headers = login(ADMIN_TOKEN)
        confirmed = confirm(pending)
        assert confirmed.status_code == 202, confirmed.text
        check_saved(0)
        assert runtime.worker.run_once().state == "succeeded"
        outcome = portal.get(f"/requests/{pending['command_id']}/review", headers=headers).json()[
            "outcome"
        ]
        assert outcome["result"] == {
            "day": str(week),
            "cell_count": 1,
            "published": False,
            "evidence_fingerprint": fingerprint,
        }
        check_saved(1)
        assert read("shared_day_sources", scope).json()["ranges"] == []
        status = read("status", {"plan_id": str(plan.id), "original": original}).json()
        assert status["current"] is None and status["shared_review_available"]

    with sessions() as db:
        original_day = report.report.days[0]
        saved = SharedDaySealService(sessions, clock=now).read_in_transaction(
            db,
            actor,
            SharedDaySealRequest(
                source=SharedDayEvidenceRequest(
                    node_id="node-a",
                    snapshot_id=original_day.snapshot_id,
                    expected_snapshot_fingerprint=original_day.snapshot_fingerprint,
                    first_seq=3,
                    last_seq=9,
                ),
                expected_evidence_fingerprint=fingerprint,
            ),
        )
        (interval,) = saved.evidence.intervals
        assert interval.all_owners_confirmed
        assert set(interval.confirmed_members) == {UUID(user) for user in users}
        assert interval.end_at - interval.start_at == timedelta(seconds=45)
