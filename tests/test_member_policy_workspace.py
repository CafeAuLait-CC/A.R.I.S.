from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import delete, select, update

from aris.apps.api.main import create_app
from aris.apps.composition.functional_reads import build_functional_reads
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.apps.composition.portal_policy import POLICY_PORTAL_COMMANDS
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import ReadToolCall
from aris.interfaces.members.own_quota import OWN_QUOTA_MEDIA_TYPE
from aris.interfaces.policy.portal import POLICY_MEDIA_TYPE, PortalPolicyConfig
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.web_paths import INTERNAL_PATHS, PUBLIC_PATHS
from aris.modules.lyra.coverage_stream_calendar import coverage_day_query
from aris.modules.lyra.current_coverage_progress import CurrentDayCoverageProgress
from aris.modules.lyra.current_period_schemas import CurrentCoveragePart, CurrentPeriodCoverage
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.recorded_model_totals import RecordedModelAmount, RecordedModelTotals
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.current_policy_usage import (
    CurrentPolicyUsageQuery,
    CurrentPolicyUsageService,
    CurrentUsageNode,
    assess_current_recorded_usage,
)
from aris.modules.nova.own_policy_usage import OwnPolicyUsageService
from aris.modules.nova.policy_source import compile_policy
from aris.modules.nova.policy_units import policy_quota_window
from aris.modules.nova.report_calendar import WeeklyReportPlan
from tests.test_policy_enforcement import enforcer
from tests.test_policy_publications import (
    adjustments,
    admin_state,
    approval,
    approval_review,
    catalog_state,
    closed,
    command_state,
    coverage,
    derivations,
    evidence,
    history_state,
    history_surface,
    ledger,
    propose,
    publication,
    publication_counts,
    publish,
    recording,
    review_surface,
    windows,
)

__all__ = [
    "adjustments",
    "admin_state",
    "approval",
    "approval_review",
    "catalog_state",
    "closed",
    "command_state",
    "coverage",
    "derivations",
    "evidence",
    "history_state",
    "history_surface",
    "ledger",
    "publication",
    "recording",
    "review_surface",
    "windows",
]

TOKEN = "fixture-portal-policy-login-123456789012345"
ORIGIN = "http://testserver"


@pytest.fixture
def policy_portal(publication, settings):
    p = publication
    requirements = p.service.requirements
    with p.service.sessions() as db:
        identity = db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == str(p.actor.actor_id),
                ExternalIdentity.provider == "slack",
                ExternalIdentity.namespace == "TFIXTURE",
            )
        ).scalar_one()
        external_id = identity.external_id
    source = p.service.catalog.exact(p.actor, p.query.source).source
    config = MemberRuntimeConfig(
        namespace=requirements.review.namespace,
        node_ids=tuple(node.node_id for node in requirements.review.approval.history.nodes),
        origin=ORIGIN,
        user_tokens=(
            {
                "token": TOKEN,
                "subject": {
                    "provider": "slack",
                    "namespace": "TFIXTURE",
                    "external_id": external_id,
                },
            },
        ),
        confirmation_key="fixture-policy-portal-confirmation-key-123456789",
        policy_workspace=PortalPolicyConfig(
            names=(source.metadata.name,), publication=requirements, initial_source=source
        ),
    )
    slack = SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id="")
    graph = build_member_components(
        p.service.sessions, settings, slack, config, clock=p.service.catalog.clock
    )
    return SimpleNamespace(
        publication=p, graph=graph, settings=settings, slack=slack, config=config
    )


def app_for(p, public=False):
    return create_app(
        p.settings,
        p.slack,
        user_commands=p.graph.portal.commands,
        usage_history=p.graph.portal.usage,
        member_portal=p.graph.portal,
        member_paths=PUBLIC_PATHS if public else INTERNAL_PATHS,
        policy_workspace=p.graph.policy_workspace,
        own_quota=p.graph.own_quota,
    )


def sign_in(client, p, paths):
    response = client.post(
        paths.account + "/login",
        json={"credential": TOKEN, "remember": False},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    csrf = p.graph.portal.login.current(
        client.cookies.get("aris_member_session")
    ).csrf.get_secret_value()
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf, "Accept": POLICY_MEDIA_TYPE}


def test_formal_portal_selection_uses_existing_routes_and_own_quota_prefers_active_source(
    policy_portal, coverage
):
    from aris.apps.composition.reservation_booking import PortalBookingConfig
    from aris.modules.nova.availability_schemas import MaintenanceCoverage

    p = policy_portal
    formal = enforcer(p.publication, coverage)
    runtime = formal.service.requirements.runtime
    now = p.publication.service.catalog.clock()
    config = p.config.model_copy(
        update={
            "policy_workspace": p.config.policy_workspace.model_copy(
                update={
                    "current_usage_nodes": runtime.nodes,
                    "enforcement_runtime": runtime,
                }
            ),
            "booking": PortalBookingConfig(
                rules=runtime.rules,
                enforcement_runtime=runtime,
                maintenance=tuple(
                    MaintenanceCoverage(
                        gpu_uuid=gpu,
                        coverage={"start_at": now, "end_at": now + timedelta(days=14)},
                        windows=(),
                    )
                    for node in runtime.nodes
                    for gpu in node.coverage_schedule.configuration.gpu_uuids
                ),
            ),
            "worker_limits": p.config.worker_limits.model_copy(
                update={"transaction_timeout_ms": 20000, "lease_seconds": 45}
            ),
        }
    )
    p.graph = build_member_components(
        p.publication.service.sessions,
        p.settings,
        p.slack,
        config,
        clock=p.publication.service.catalog.clock,
    )
    for paths in (INTERNAL_PATHS, PUBLIC_PATHS):
        with TestClient(app_for(p, public=paths is PUBLIC_PATHS)) as client:
            headers = sign_in(client, p, paths)
            status = read(client, paths, headers, "status").json()
            assert (
                status["enforcement_requirements_fingerprint"]
                == formal.service.requirements.fingerprint
            )
            history = read(client, paths, headers, "enforcements", {"name": runtime.name})
            assert history.status_code == 200 and history.json()["current"] is None
            prepared = read(
                client, paths, headers, "prepare_enforcement", formal.query.model_dump(mode="json")
            )
            assert prepared.status_code == 200, prepared.text
            assert prepared.json()["command"] == "policy.configure_enforcement"
            if paths is INTERNAL_PATHS:
                assert (
                    perform(client, p, paths, headers, prepared.json(), cancel=True)["state"]
                    == "cancelled"
                )
            else:
                done = perform(client, p, paths, headers, prepared.json())
                assert done["state"] == "succeeded"
                current = read(
                    client, paths, headers, "enforcements", {"name": runtime.name}
                ).json()["current"]
                assert current["enabled"] and current["source"] == formal.query.source.model_dump(
                    mode="json"
                )
                own = client.post(
                    paths.account + "/general",
                    json={"node_id": runtime.nodes[0].node_id},
                    headers={**headers, "Accept": OWN_QUOTA_MEDIA_TYPE},
                )
                assert own.status_code == 200, own.text
                assert own.json()["mode"] == "enforced" and not own.json()["admission_authorized"]
                assert not any(
                    key in own.json()
                    for key in ("signers", "published_by", "source", "requirements")
                )
                snapshot = read(client, paths, headers, "quota_settings", {"name": runtime.name})
                assert snapshot.status_code == 200, snapshot.text
                values = snapshot.json()
                default = read(client, paths, headers, "quota_settings")
                assert default.status_code == 200 and default.json() == values
                invalid = read(client, paths, headers, "quota_settings", {"name": None})
                assert invalid.status_code == 422
                source = values["source"]["spec"]
                changed_rules = {**source["reservation"], "max_duration_seconds": 7200}
                prepared_settings = read(
                    client,
                    paths,
                    headers,
                    "prepare_quota_settings",
                    {
                        "name": runtime.name,
                        "expected_current": values["current"],
                        "expected_runtime_fingerprint": values["runtime_fingerprint"],
                        "expected_catalog_version": values["latest_catalog_version"],
                        "values": {
                            "limits": sorted(
                                source["quota"]["node_limits"], key=lambda row: row["node_id"]
                            ),
                            "reservation": changed_rules,
                        },
                    },
                )
                assert prepared_settings.status_code == 200, prepared_settings.text
                intent = prepared_settings.json()
                assert intent["command"] == "policy.update_quota_settings"
                assert (
                    perform(client, p, paths, headers, intent, cancel=True)["state"] == "cancelled"
                )
                assert (
                    read(client, paths, headers, "quota_settings", {"name": runtime.name}).json()
                    == values
                )
                assert perform(client, p, paths, headers, intent)["state"] == "succeeded"
                saved = read(
                    client, paths, headers, "quota_settings", {"name": runtime.name}
                ).json()
                assert saved["source"]["spec"]["reservation"] == changed_rules
                assert saved["current"] != values["current"]
                assert saved["effective_idle_reclaim"] == {"mode": "disabled"}
                idle = {
                    "mode": "enabled",
                    "observation_seconds": 900,
                    "grace_seconds": 600,
                    "utilization_below_percent": 1,
                    "action": "release_reservation",
                }
                update = {
                    **intent["parameters"],
                    "expected_current": saved["current"],
                    "expected_catalog_version": saved["latest_catalog_version"],
                    "values": {**intent["parameters"]["values"], "idle_reclaim": idle},
                }
                confirm_idle = read(client, paths, headers, "prepare_quota_settings", update)
                assert confirm_idle.status_code == 200, confirm_idle.text
                lines = " ".join(confirm_idle.json()["lines"])
                assert "空闲 15 分钟" in lines and "宽限 10 分钟" in lines
                assert "不自动释放" in lines
                assert read(client, paths, headers, "quota_settings").json() == saved
                assert (
                    perform(client, p, paths, headers, confirm_idle.json())["state"] == "succeeded"
                )
                active = read(client, paths, headers, "quota_settings").json()
                assert (
                    active["effective_idle_reclaim"]
                    == active["source"]["spec"]["idle_reclaim"]
                    == idle
                )
                assert active["source"]["spec"]["reservation"] == changed_rules


def read(client, paths, headers, action, query=None):
    return client.post(
        paths.account + "/general", json={"action": action, "query": query or {}}, headers=headers
    )


def perform(client, p, paths, headers, prepared, *, cancel=False):
    submitted = client.post(
        paths.commands,
        json={"command": prepared["command"], "parameters": prepared["parameters"]},
        headers={**headers, "Accept": "application/json", "Idempotency-Key": str(uuid4())},
    )
    assert submitted.status_code == 202, submitted.text
    proposal = submitted.json()["outcome"]
    assert proposal["state"] == "awaiting_confirmation"
    review = client.get(paths.commands + "/" + proposal["command_id"] + "/review")
    assert review.status_code == 200, review.text
    assert review.json()["request"]["parameters"] == prepared["parameters"]
    endpoint = paths.cancel if cancel else "confirm"
    result = client.post(
        paths.commands + "/" + proposal["command_id"] + "/" + endpoint,
        json={} if cancel else {"proof": proposal["proof"]},
        headers={**headers, "Accept": "application/json", "Idempotency-Key": str(uuid4())},
    )
    assert result.status_code == (200 if cancel else 202), result.text
    if cancel:
        return result.json()["outcome"]
    worker = p.graph.worker.run_once()
    assert worker and worker.state == "succeeded", worker
    return client.get(paths.commands + "/" + proposal["command_id"] + "/review").json()["outcome"]


@pytest.mark.parametrize("public", [False, True])
def test_policy_workspace_reuses_cookie_csrf_and_confirmed_worker_without_new_paths(
    policy_portal, public
):
    p = policy_portal
    paths = PUBLIC_PATHS if public else INTERNAL_PATHS
    assert set(POLICY_PORTAL_COMMANDS) <= set(p.graph.worker.commands.commands)
    with TestClient(app_for(p, public)) as client:
        headers = sign_in(client, p, paths)
        session = client.get(paths.account + "/session")
        assert session.status_code == 200 and session.json()["policy_workspace_available"]
        status = read(client, paths, headers, "status")
        assert (
            status.status_code == 200
            and status.json()["can_publish"]
            and not status.json()["can_approve"]
        )
        catalog = read(client, paths, headers, "catalog", {"name": p.publication.query.source.name})
        assert catalog.status_code == 200 and catalog.json()["versions"]
        query = p.publication.query.model_dump(mode="json")
        before = publication_counts(p.publication)
        preview = read(client, paths, headers, "prepare_publication", query)
        assert preview.status_code == 200, preview.text
        prepared = preview.json()
        assert (
            prepared["command"] == "policy.publish_shadow"
            and publication_counts(p.publication) == before
        )
        cancelled = perform(client, p, paths, headers, prepared, cancel=True)
        assert cancelled["state"] == "cancelled" and publication_counts(p.publication) == before
        outcome = perform(client, p, paths, headers, prepared)
        assert outcome["state"] == "succeeded" and outcome["result"]["mode"] == "shadow"
        assert publication_counts(p.publication) == (1, 1)
        history = read(client, paths, headers, "publications", {"name": query["source"]["name"]})
        assert history.status_code == 200 and history.json()["current"]["source"]["version"] == 2
        assert (
            "PRIVATE_REVIEW_REASON" not in history.text and "canonical_approval" not in history.text
        )
        first = history.json()["current"]
        source = p.config.policy_workspace.initial_source.model_dump(mode="json")
        source["metadata"]["version"] = 3
        source["spec"]["reservation"]["max_duration_seconds"] += 60
        import json

        draft = read(
            client,
            paths,
            headers,
            "validate_draft",
            {
                "source_text": json.dumps(source),
                "reason": "Fixture member policy draft",
                "base": query["source"],
                "expected_base_fingerprint": query["expected_source_fingerprint"],
            },
        )
        assert draft.status_code == 200, draft.text
        made = perform(client, p, paths, headers, draft.json())["result"]
        state = p.publication.review.state
        window = state.recording.state.saved.window
        node = state.request.history[0].node_id
        windows = read(
            client,
            paths,
            headers,
            "windows",
            {
                "node_id": node,
                "start_at": window.query.start_at.isoformat(),
                "end_at": window.query.end_at.isoformat(),
            },
        )
        assert windows.status_code == 200 and windows.json()["items"], windows.text
        item = windows.json()["items"][0]
        assert item["selection"]["owner_id"] == str(p.publication.actor.actor_id)
        sample = read(
            client,
            paths,
            headers,
            "prepare_history",
            {
                "reference": made["reference"],
                "expected_fingerprint": made["fingerprint"],
                "node_id": node,
                "snapshot_id": item["selection"]["snapshot_id"],
                "expected_snapshot_fingerprint": item["selection"]["expected_snapshot_fingerprint"],
                "period_at": state.recording.request.query.period_at.isoformat(),
                "expected_implementation_ref": (
                    p.config.policy_workspace.publication.review.approval.history.implementation_ref
                ),
            },
        )
        assert sample.status_code == 200, sample.text
        saved = perform(client, p, paths, headers, sample.json())["result"]
        endorse = {
            "source": made["reference"],
            "expected_source_fingerprint": made["fingerprint"],
            "expected_requirements_fingerprint": status.json()["approval_requirements_fingerprint"],
            "history": [
                {"node_id": node, "id": saved["id"], "expected_fingerprint": saved["fingerprint"]}
            ],
            "reason": "Explicit member fixture approval",
        }
        assert read(client, paths, headers, "prepare_approval", endorse).status_code == 403
        with p.publication.service.sessions.begin() as db:
            role = db.scalar(select(Role.id).where(Role.name == "fixture-publisher"))
            permission = db.scalar(select(Permission.id).where(Permission.name == "policy.approve"))
            db.add(RolePermission(role_id=role, permission_id=permission))
        approved = read(client, paths, headers, "prepare_approval", endorse)
        assert approved.status_code == 200, approved.text
        perform(client, p, paths, headers, approved.json())
        next_query = {
            **query,
            "source": made["reference"],
            "expected_source_fingerprint": made["fingerprint"],
            "expected_current": first["reference"],
        }
        next_preview = read(client, paths, headers, "prepare_publication", next_query)
        assert next_preview.status_code == 200, next_preview.text
        second = perform(client, p, paths, headers, next_preview.json())["result"]
        rollback = read(
            client,
            paths,
            headers,
            "prepare_publication",
            {
                **query,
                "expected_current": {"id": second["id"], "fingerprint": second["fingerprint"]},
                "rollback_to": first["reference"],
            },
        )
        assert rollback.status_code == 200, rollback.text
        perform(client, p, paths, headers, rollback.json())
        final = read(client, paths, headers, "publications", {"name": query["source"]["name"]})
        assert (
            final.json()["current"]["action"] == "rollback"
            and final.json()["current"]["revision"] == 3
        )
        assert publication_counts(p.publication) == (3, 3)
        # Retracting one's approval preserves the prior publication history and
        # blocks a later selection of that source. Cancel remains read-only.
        own = read(
            client,
            paths,
            headers,
            "approvals",
            {"source": made["reference"], "expected_source_fingerprint": made["fingerprint"]},
        )
        assert own.status_code == 200 and len(own.json()["items"]) == 1
        record = own.json()["items"][0]
        retract = {
            "command": "policy.revoke_source_approval",
            "parameters": {
                "source": made["reference"],
                "expected_source_fingerprint": made["fingerprint"],
                "approval_id": record["id"],
                "expected_approval_fingerprint": record["fingerprint"],
                "reason": "Own fixture approval retracted",
            },
        }
        assert perform(client, p, paths, headers, retract, cancel=True)["state"] == "cancelled"
        still_approved = read(client, paths, headers, "approvals", own.json()["query"])
        assert still_approved.json()["items"][0]["revocation_id"] is None
        perform(client, p, paths, headers, retract)
        revoked = read(client, paths, headers, "approvals", own.json()["query"])
        assert revoked.json()["items"][0]["revocation_id"] is not None
        unchanged = read(client, paths, headers, "publications", {"name": query["source"]["name"]})
        assert unchanged.json() == final.json()
        denied = read(
            client,
            paths,
            headers,
            "prepare_publication",
            {**next_query, "expected_current": final.json()["current"]["reference"]},
        )
        assert denied.status_code == 409 and denied.json()["error"]["code"] == (
            "POLICY_REVIEW_INCOMPLETE"
        )


def test_policy_workspace_rejects_no_csrf_foreign_names_and_current_permission_loss(policy_portal):
    p = policy_portal
    paths = PUBLIC_PATHS
    with TestClient(app_for(p, True)) as client:
        assert (
            read(
                client, paths, {"Origin": ORIGIN, "Accept": POLICY_MEDIA_TYPE}, "status"
            ).status_code
            == 401
        )
        headers = sign_in(client, p, paths)
        assert (
            read(
                client, paths, {"Origin": ORIGIN, "Accept": POLICY_MEDIA_TYPE}, "status"
            ).status_code
            == 403
        )
        assert (
            read(client, paths, headers, "catalog", {"name": "outside-fixture"}).status_code == 403
        )
        raw = p.config.policy_workspace.initial_source.model_dump(mode="json")
        raw["metadata"]["name"] = "outside-fixture"
        submitted = client.post(
            paths.commands,
            json={
                "command": "policy.record_draft",
                "parameters": {"source": raw, "reason": "Attempt outside configured names"},
            },
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert submitted.status_code == 403
        assert read(client, paths, headers, "status", {"owner_id": str(uuid4())}).status_code == 422
        with p.publication.service.sessions.begin() as db:
            db.execute(
                delete(RoleBinding).where(RoleBinding.user_id == str(p.publication.actor.actor_id))
            )
        denied = read(client, paths, headers, "status")
        assert denied.status_code == 403
        assert not client.get(paths.account + "/session").json()["policy_workspace_available"]
        assert publication_counts(p.publication) == (0, 0)


def own_model_evidence(query, owner, method, amount=1000000):
    draft = RecordedModelTotals.model_construct(
        owner_id=owner,
        query=query,
        ledger=UsageLedgerHead(node_id=query.node_id, revision=1, fingerprint="a" * 64),
        read_at=query.end_at + timedelta(seconds=1),
        selection_fingerprint="b" * 64,
        recorded_microseconds=amount,
        amounts=(
            RecordedModelAmount(
                model="fixture GPU",
                timing_fingerprint=method.expected_timing_fingerprint,
                posting_configuration_fingerprint=method.expected_posting_configuration_fingerprint,
                recorded_microseconds=amount,
            ),
        ),
        fingerprint="0" * 64,
    )
    return RecordedModelTotals.model_validate(
        {
            **draft.model_dump(mode="json"),
            "fingerprint": draft.content_fingerprint(),
        }
    )


def test_current_trial_reads_own_server_period_and_rechecks_selected_version(
    publication, monkeypatch
):
    p = publication
    assert publish(p, propose(p)).state == "succeeded"
    current = p.service.history(p.actor, p.query.source.name).current
    source = p.service.catalog.exact(p.actor, current.source).source
    method = CurrentUsageNode(
        node_id=source.spec.quota.node_limits[0].node_id,
        expected_timing_fingerprint="c" * 64,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    seen = []

    def read(actor, query):
        seen.append((actor, query))
        return own_model_evidence(query, actor.actor_id, method)

    usage = CurrentPolicyUsageService(
        p.service, SimpleNamespace(model_totals=read), (method,), clock=p.service.catalog.clock
    )
    query = CurrentPolicyUsageQuery(
        name=current.source.name, node_id=method.node_id, expected_current=current.reference
    )
    result = usage.read(p.actor, query)
    assert seen[0][0] == p.actor and result.owner_id == p.actor.actor_id
    assert seen[0][1].snapshot is None and seen[0][1].start_at == result.period.start_at
    assert not result.admission_authorized and not result.quota_usage_available
    assert result.remaining_gpu_seconds is None
    assert result.reason == "RECORDED_LOWER_BOUND_ONLY" and result.limit is not None
    with pytest.raises(ValidationError):
        CurrentPolicyUsageQuery.model_validate({**query.model_dump(), "owner_id": uuid4()})
    original = p.service.history
    calls = []

    def changed(*args, **kwargs):
        value = original(*args, **kwargs)
        calls.append(1)
        return value if len(calls) == 1 else value.model_copy(update={"current": None})

    monkeypatch.setattr(p.service, "history", changed)
    with pytest.raises(DomainError) as denied:
        usage.read(p.actor, query)
    assert denied.value.code == "CONFLICT"


def test_current_trial_includes_bound_day_progress_without_turning_it_into_quota(
    publication, coverage
):
    p = publication
    assert publish(p, propose(p)).state == "succeeded"
    current = p.service.history(p.actor, p.query.source.name).current
    source = p.service.catalog.exact(p.actor, current.source).source
    config = coverage.service.configuration.model_copy(
        update={"method": "indexed_sampled_residency_edges"}
    )
    day = p.service.catalog.clock().astimezone(ZoneInfo(source.spec.timezone)).date()
    schedule = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="fixture-current-coverage",
            report_type="usage.node",
            owner_id=p.actor.actor_id,
            scope={"type": "node", "id": config.trace.node_id},
            timezone=source.spec.timezone,
            first_week=day - timedelta(days=day.weekday()),
        ),
        configuration=config,
        daily_rollups=True,
    )
    method = CurrentUsageNode(
        node_id=source.spec.quota.node_limits[0].node_id,
        expected_timing_fingerprint=config.recording.timing_fingerprint,
        expected_posting_configuration_fingerprint=config.recording.fingerprint,
        expected_coverage_configuration_fingerprint=config.fingerprint,
        coverage_schedule=schedule,
    )
    seen = []

    def progress(actor, query):
        from zoneinfo import ZoneInfo

        seen.append((actor, query))
        day = coverage_day_query(
            query.node_id, query.at.astimezone(ZoneInfo(query.timezone)).date(), query.timezone
        )
        draft = CurrentDayCoverageProgress.model_construct(
            query=query,
            day=day,
            processed_until=None,
            pending_batches=None,
            has_unknown=None,
            state="not_started",
            read_at=query.at,
            fingerprint="0" * 64,
        )
        return CurrentDayCoverageProgress.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
        )

    selected_periods = []

    def captured_period(actor, request):
        selected_periods.append((actor, request))
        count = len(config.gpu_uuids)
        parts = tuple(
            CurrentCoveragePart(
                start_at=start,
                end_at=end,
                source="saved_day" if index < len(request.daily_snapshot_ids) else "current_day",
                processed_until=start,
                own_verified_microseconds=None,
                known_gpu_microseconds=0,
                unknown_gpu_microseconds=0,
                uncovered_gpu_microseconds=0,
                pending_gpu_microseconds=count * ((end - start) // timedelta(microseconds=1)),
                requires_review=False,
            )
            for index, (start, end) in enumerate(request.periods())
        )
        draft = CurrentPeriodCoverage.model_construct(
            query=request.query.model_copy(update={"owner_id": actor.actor_id}),
            configuration_fingerprint=config.fingerprint,
            gpu_count=count,
            parts=parts,
            own_verified_microseconds=None,
            known_gpu_microseconds=0,
            unknown_gpu_microseconds=0,
            uncovered_gpu_microseconds=0,
            pending_gpu_microseconds=sum(part.pending_gpu_microseconds for part in parts),
            requires_review=False,
            read_at=request.query.end_at,
            fingerprint="0" * 64,
        )
        return CurrentPeriodCoverage.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
        )

    usage = CurrentPolicyUsageService(
        p.service,
        SimpleNamespace(
            model_totals=lambda actor, query: own_model_evidence(query, actor.actor_id, method)
        ),
        (method,),
        clock=p.service.catalog.clock,
        day_progress=SimpleNamespace(read=progress),
        period_coverage=SimpleNamespace(read=captured_period),
    )
    result = usage.read(
        p.actor,
        CurrentPolicyUsageQuery(
            name=current.source.name, node_id=method.node_id, expected_current=current.reference
        ),
    )
    assert seen[0][0] == p.actor and result.day_progress.state == "not_started"
    assert selected_periods[0][0] == p.actor
    assert selected_periods[0][1].query.start_at == result.period.start_at
    assert selected_periods[0][1].query.end_at == result.assessed_at
    assert result.period_coverage.own_verified_microseconds is None
    assert not result.period_coverage.quota_usage_available

    def combined(subject, request):
        assert subject == p.actor and request == selected_periods[0][1]
        return result.period_coverage, result.day_progress

    assert usage.period_coverage is not None
    usage.period_coverage = SimpleNamespace(
        progress_reader=usage.day_progress,
        read_with_progress=combined,
        read=lambda *_: pytest.fail("duplicate period read"),
    )
    joined = usage.read(
        p.actor,
        CurrentPolicyUsageQuery(
            name=current.source.name, node_id=method.node_id, expected_current=current.reference
        ),
    )
    assert len(seen) == 1
    assert joined == result

    def totals_and_progress(subject, request):
        assert subject == p.actor and request.ledger_anchor is None
        return result.evidence, result.period_coverage, result.day_progress

    current_query = CurrentPolicyUsageQuery(
        name=current.source.name, node_id=method.node_id, expected_current=current.reference
    )
    usage.period_coverage.read_with_totals = totals_and_progress
    usage.period_coverage.totals_reader = SimpleNamespace()
    assert usage.read(p.actor, current_query) == result
    usage.period_coverage.totals_reader = usage.usage
    usage.usage.model_totals = lambda *_: pytest.fail("duplicate ledger read")
    usage.period_coverage.read_with_progress = lambda *_: pytest.fail("duplicate coverage read")
    assert usage.read(p.actor, current_query) == result
    with pytest.raises(ValidationError):
        CurrentUsageNode.model_validate(
            {**method.model_dump(), "expected_coverage_configuration_fingerprint": "f" * 64}
        )
    assert (
        seen[0][1].expected_configuration_fingerprint
        == method.expected_coverage_configuration_fingerprint
    )
    assert (
        result.remaining_gpu_seconds is None
        and not result.quota_usage_available
        and not result.admission_authorized
    )


def test_current_recorded_calculation_is_exact_and_never_invents_remaining_quota(publication):
    from fractions import Fraction

    from aris.modules.lyra.usage_history import UsageHistoryQuery

    p = publication
    assert publish(p, propose(p)).state == "succeeded"
    current = p.service.history(p.actor, p.query.source.name).current
    source = p.service.catalog.exact(p.actor, current.source).source
    compiled = compile_policy(
        source.model_copy(update={"spec": source.spec.model_copy(update={"role_overrides": ()})})
    )
    # Synthetic source identity for a pure calculator; this is no stored publication.
    current = current.model_copy(update={"source_fingerprint": compiled.fingerprint})
    at = p.service.catalog.clock()
    period = policy_quota_window(compiled.source.spec, at)
    method = CurrentUsageNode(
        node_id=compiled.source.spec.quota.node_limits[0].node_id,
        expected_timing_fingerprint="c" * 64,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    query = UsageHistoryQuery(
        node_id=method.node_id,
        start_at=period.start_at,
        end_at=at,
        timezone=compiled.source.spec.timezone,
    )
    evidence = own_model_evidence(query, p.actor.actor_id, method)
    result = assess_current_recorded_usage(compiled, current, p.actor, method, at, evidence)
    assert (
        result.recorded_weighted_gpu_seconds.numerator,
        result.recorded_weighted_gpu_seconds.denominator,
    ) == (1, 3)
    assert result.state == "recorded_below_limit" and result.remaining_gpu_seconds is None
    balance = result.recorded_balance
    assert balance is not None and not balance.complete_usage_assessed
    upper = balance.remaining_upper_bound_gpu_seconds
    assert Fraction(upper.numerator, upper.denominator) == result.limit.gpu_seconds - Fraction(1, 3)
    large = own_model_evidence(query, p.actor.actor_id, method, amount=500 * 86400 * 1000000)
    exhausted = assess_current_recorded_usage(compiled, current, p.actor, method, at, large)
    assert exhausted.state == "recorded_limit_reached"
    assert exhausted.recorded_balance.remaining_upper_bound_gpu_seconds.numerator == 0
    wrong = method.model_copy(update={"expected_timing_fingerprint": "f" * 64})
    mismatch = assess_current_recorded_usage(compiled, current, p.actor, wrong, at, evidence)
    assert mismatch.state == "not_evaluated" and mismatch.recorded_weighted_gpu_seconds is None
    assert mismatch.recorded_balance is None
    from aris.modules.nova.policy_schemas import GpuAllocationPolicy

    rules = compiled.source.model_dump(mode="json")
    rules["spec"]["role_overrides"] = [
        {
            "role": "fixture-reviewer",
            "priority": 1,
            "limits": {"quota_limit": {"kind": "limited", "gpu_seconds": 2}},
        }
    ]
    role_source = compile_policy(GpuAllocationPolicy.model_validate(rules))
    unknown_role = assess_current_recorded_usage(
        role_source,
        current.model_copy(update={"source_fingerprint": role_source.fingerprint}),
        p.actor,
        method,
        at,
        evidence,
    )
    assert unknown_role.reason == "ROLE_OVERRIDES_NOT_EVALUATED" and unknown_role.limit is None
    assert unknown_role.recorded_balance is None
    from aris.core.access.schemas import CurrentGlobalRoles, GlobalRoleQuery
    from aris.modules.nova.policy_role_context import select_role_context

    role_context = select_role_context(
        role_source,
        CurrentGlobalRoles(
            query=GlobalRoleQuery(
                user_id=p.actor.actor_id,
                provider="slack",
                namespace="TFIXTURE",
                role_names=("fixture-reviewer",),
            ),
            directory_revision=1,
            matched_roles=("fixture-reviewer",),
        ),
    )
    known_role = assess_current_recorded_usage(
        role_source,
        current.model_copy(update={"source_fingerprint": role_source.fingerprint}),
        p.actor,
        method,
        at,
        evidence,
        role_context=role_context,
    )
    assert known_role.limit.gpu_seconds == 2 and known_role.role_context == role_context
    assert Fraction(
        known_role.recorded_weighted_gpu_seconds.numerator,
        known_role.recorded_weighted_gpu_seconds.denominator,
    ) == Fraction(1, 3)
    assert Fraction(
        known_role.recorded_balance.remaining_upper_bound_gpu_seconds.numerator,
        known_role.recorded_balance.remaining_upper_bound_gpu_seconds.denominator,
    ) == Fraction(5, 3)
    with pytest.raises(DomainError, match="selection differs"):
        assess_current_recorded_usage(
            compiled, current, p.actor, method, at, own_model_evidence(query, uuid4(), method)
        )


@pytest.mark.parametrize("approval", ["global_roles"], indirect=True)
def test_current_usage_reads_current_global_roles_and_rejects_a_change_during_read(publication):
    from aris.core.access.service import AccessService

    p = publication
    with p.service.sessions.begin() as db:
        lower = db.scalar(select(Role.id).where(Role.name == "fixture-profile-editor"))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(p.actor.actor_id),
                role_id=lower,
                scope_type="global",
                scope_id="*",
            )
        )
    assert publish(p, propose(p)).state == "succeeded"
    current = p.service.history(p.actor, p.query.source.name).current
    source = p.service.catalog.exact(p.actor, current.source).source
    method = CurrentUsageNode(
        node_id=source.spec.quota.node_limits[0].node_id,
        expected_timing_fingerprint="c" * 64,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    remove = {"active": False}

    def totals(actor, query):
        if remove["active"]:
            with p.service.sessions.begin() as db:
                role = db.scalar(select(Role.id).where(Role.name == "fixture-secondary-approver"))
                db.execute(
                    delete(RoleBinding).where(
                        RoleBinding.user_id == str(actor.actor_id), RoleBinding.role_id == role
                    )
                )
        return own_model_evidence(query, actor.actor_id, method)

    usage = CurrentPolicyUsageService(
        p.service,
        SimpleNamespace(model_totals=totals),
        (method,),
        clock=p.service.catalog.clock,
        roles=AccessService(p.service.sessions),
        namespace=p.service.requirements.review.namespace,
    )
    query = CurrentPolicyUsageQuery(
        name=current.source.name, node_id=method.node_id, expected_current=current.reference
    )
    result = usage.read(p.actor, query)
    assert (
        result.state == "unlimited"
        and result.limit.kind == "unlimited"
        and result.recorded_weighted_gpu_seconds is not None
    )
    assert result.role_context.selected_role == "fixture-secondary-approver"
    remove["active"] = True
    with pytest.raises(DomainError, match="roles changed"):
        usage.read(p.actor, query)
    remove["active"] = False
    after = usage.read(p.actor, query)
    assert (
        after.limit.gpu_seconds == 3600
        and after.recorded_weighted_gpu_seconds == result.recorded_weighted_gpu_seconds
    )
    assert after.role_context.selected_role == "fixture-profile-editor"


def test_remaining_upper_bound_uses_verified_gaps_without_adding_overlapping_sources(publication):
    from aris.modules.lyra.usage_history import UsageHistoryQuery
    from aris.modules.nova.policy_schemas import GpuAllocationPolicy

    p = publication
    assert publish(p, propose(p)).state == "succeeded"
    current = p.service.history(p.actor, p.query.source.name).current
    original = p.service.catalog.exact(p.actor, current.source).source
    rules = original.model_dump(mode="json")
    rules["spec"]["role_overrides"] = []
    rules["spec"]["quota"]["node_limits"][0]["limit"] = {"kind": "limited", "gpu_seconds": 1000}
    rules["spec"]["gpu_time_weights"] = {
        "default_weight": {"numerator": 1, "denominator": 1},
        "model_weights": [],
    }
    method = CurrentUsageNode(
        node_id="node-a",
        expected_timing_fingerprint="c" * 64,
        expected_posting_configuration_fingerprint="d" * 64,
        expected_coverage_configuration_fingerprint="e" * 64,
    )
    at = p.service.catalog.clock()
    spec = GpuAllocationPolicy.model_validate(rules)
    period = policy_quota_window(spec.spec, at)
    query = UsageHistoryQuery(
        node_id=method.node_id, start_at=period.start_at, end_at=at, timezone=spec.spec.timezone
    )
    raw = own_model_evidence(query, p.actor.actor_id, method, amount=120000000)
    pending = 5000000
    unknown = 120000000
    part = CurrentCoveragePart(
        start_at=period.start_at,
        end_at=at,
        source="current_day",
        source_fingerprint="f" * 64,
        processed_until=at - timedelta(seconds=5),
        own_verified_microseconds=120000000,
        known_gpu_microseconds=(at - period.start_at) // timedelta(microseconds=1)
        - pending
        - unknown,
        unknown_gpu_microseconds=unknown,
        uncovered_gpu_microseconds=0,
        pending_gpu_microseconds=pending,
        requires_review=False,
        own_verified_retained_gap_microseconds=30000000,
        gap_assessment_complete=False,
        session_evidence_fingerprint="b" * 64,
        unverified_short_gap_microseconds=7_000_000,
        session_boundary_uncertainty_gpu_microseconds=13_000_000,
    )
    draft = CurrentPeriodCoverage.model_construct(
        query=UsageWindowQuery(**query.model_dump(exclude={"snapshot"}), owner_id=p.actor.actor_id),
        configuration_fingerprint="e" * 64,
        gpu_count=1,
        parts=(part,),
        own_verified_microseconds=120000000,
        known_gpu_microseconds=part.known_gpu_microseconds,
        unknown_gpu_microseconds=unknown,
        uncovered_gpu_microseconds=0,
        pending_gpu_microseconds=pending,
        requires_review=False,
        read_at=at,
        verified_short_gaps_included=True,
        session_evidence_state="partial",
        own_verified_retained_gap_microseconds=30000000,
        own_verified_session_microseconds=150000000,
        fingerprint="0" * 64,
    )
    coverage = CurrentPeriodCoverage.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
    for rates, expected, basis, included, upper in (
        ([], 150, "uniform_session", True, 295),
        (
            [{"model": "other GPU", "weight": {"numerator": 2, "denominator": 1}}],
            150,
            "minimum_session_weight",
            True,
            470,
        ),
        (
            [{"model": "fixture GPU", "weight": {"numerator": 2, "denominator": 1}}],
            240,
            "recorded_models",
            False,
            590,
        ),
    ):
        rules["spec"]["gpu_time_weights"]["model_weights"] = rates
        compiled = compile_policy(GpuAllocationPolicy.model_validate(rules))
        result = assess_current_recorded_usage(
            compiled,
            current.model_copy(update={"source_fingerprint": compiled.fingerprint}),
            p.actor,
            method,
            at,
            raw,
            period_coverage=coverage,
        )
        balance = result.recorded_balance
        assert balance.minimum_used_gpu_seconds.numerator == expected
        assert balance.minimum_used_gpu_seconds.denominator == 1
        assert (
            balance.verified_short_gaps_included == included and balance.model_weight_basis == basis
        )
        assert (
            balance.remaining_upper_bound_gpu_seconds.numerator
            == result.limit.gpu_seconds - expected
        )
        assert not balance.complete_usage_assessed and result.remaining_gpu_seconds is None
        assert balance.captured_bound_reason == "CAPTURED_SOURCES_ALIGNED"
        assert balance.captured_uncertainty_gpu_microseconds == 145_000_000
        assert balance.captured_usage_upper_bound_gpu_seconds.numerator == upper
        assert balance.captured_remaining_lower_bound_gpu_seconds.numerator == 1000 - upper
        assert not balance.current_ledger_revisions_verified
        assert not balance.admission_authorized
    from aris.modules.nova.recorded_quota_balance import recorded_quota_balance

    def changed_part(**updates):
        changed = coverage.model_copy(
            update={
                "parts": (part.model_copy(update=updates),),
                "requires_review": updates.get("requires_review", False),
            }
        )
        return CurrentPeriodCoverage.model_validate(
            {**changed.model_dump(mode="json"), "fingerprint": changed.content_fingerprint()}
        )

    for changed, expected_reason in (
        (None, "COVERAGE_NOT_AVAILABLE"),
        (changed_part(requires_review=True), "SOURCE_REVIEW_REQUIRED"),
        (
            changed_part(
                unverified_short_gap_microseconds=None,
                session_boundary_uncertainty_gpu_microseconds=None,
            ),
            "SESSION_NOT_ASSESSED",
        ),
    ):
        unavailable = recorded_quota_balance(
            spec.spec.quota.node_limits[0].limit, spec.spec.gpu_time_weights, raw, changed
        )
        assert unavailable.captured_bound_reason == expected_reason
        assert unavailable.captured_usage_upper_bound_gpu_seconds is None
        assert unavailable.captured_remaining_lower_bound_gpu_seconds is None
    mismatch = recorded_quota_balance(
        spec.spec.quota.node_limits[0].limit,
        spec.spec.gpu_time_weights,
        own_model_evidence(query, p.actor.actor_id, method, amount=121000000),
        coverage,
    )
    assert mismatch.captured_bound_reason == "RESIDENCY_CAPTURE_MISMATCH"
    from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck

    check = CapturedLedgerCheck.model_construct(
        node_id=coverage.query.node_id,
        start_at=coverage.query.start_at,
        end_at=coverage.query.end_at,
        configuration_fingerprint=coverage.configuration_fingerprint,
        captures_fingerprint="a" * 64,
        captures=1,
        anchor=raw.ledger,
        checked_through=raw.ledger,
        sources_unchanged=True,
        anchor_unchanged=True,
        fingerprint="0" * 64,
    )
    for unchanged in (True, False):
        change = check.model_copy(update={"sources_unchanged": unchanged})
        change = CapturedLedgerCheck.model_validate(
            {**change.model_dump(mode="json"), "fingerprint": change.content_fingerprint()}
        )
        selected = coverage.model_copy(update={"ledger_check": change})
        selected = CurrentPeriodCoverage.model_validate(
            {**selected.model_dump(mode="json"), "fingerprint": selected.content_fingerprint()}
        )
        checked = recorded_quota_balance(
            spec.spec.quota.node_limits[0].limit, spec.spec.gpu_time_weights, raw, selected
        )
        assert checked.current_ledger_revisions_verified == unchanged
        assert (checked.captured_usage_upper_bound_gpu_seconds is not None) == unchanged
        for excess in (-1, pending, unknown, pending + unknown, pending + unknown + 1):
            bounded = recorded_quota_balance(
                spec.spec.quota.node_limits[0].limit,
                spec.spec.gpu_time_weights,
                own_model_evidence(query, p.actor.actor_id, method, amount=120000000 + excess),
                selected,
            )
            if unchanged and 0 < excess <= pending + unknown:
                assert bounded.captured_bound_reason == "RESIDENCY_WITHIN_UNCERTAINTY"
                assert bounded.captured_usage_upper_bound_gpu_seconds.numerator == 295
                assert bounded.captured_usage_upper_bound_gpu_seconds.denominator == 1
                assert bounded.captured_uncertainty_gpu_microseconds == 145000000
            else:
                assert bounded.captured_usage_upper_bound_gpu_seconds is None
                assert bounded.captured_bound_reason == (
                    "RESIDENCY_CAPTURE_MISMATCH" if unchanged else "LEDGER_REVISED"
                )
        if not unchanged:
            assert checked.captured_bound_reason == "LEDGER_REVISED"
        assert not checked.admission_authorized
    rules["spec"]["gpu_time_weights"]["model_weights"] = []
    rules["spec"]["quota"]["node_limits"][0]["limit"]["gpu_seconds"] = 130
    compiled = compile_policy(GpuAllocationPolicy.model_validate(rules))
    exhausted = assess_current_recorded_usage(
        compiled,
        current.model_copy(update={"source_fingerprint": compiled.fingerprint}),
        p.actor,
        method,
        at,
        raw,
        period_coverage=coverage,
    )
    assert exhausted.recorded_weighted_gpu_seconds.numerator == 120
    assert exhausted.state == "recorded_limit_reached"
    assert exhausted.recorded_balance.remaining_upper_bound_gpu_seconds.numerator == 0


def test_current_usage_uses_existing_session_route_without_client_owner_or_period(policy_portal):
    p = policy_portal
    assert publish(p.publication, propose(p.publication)).state == "succeeded"
    current = p.publication.service.history(
        p.publication.actor, p.publication.query.source.name
    ).current
    history_node = p.config.policy_workspace.publication.review.approval.history.nodes[0]
    method = CurrentUsageNode(
        node_id=history_node.node_id,
        expected_timing_fingerprint=history_node.expected_timing_fingerprint,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    p.config = p.config.model_copy(
        update={
            "policy_workspace": p.config.policy_workspace.model_copy(
                update={"current_usage_nodes": (method,)}
            )
        }
    )
    p.graph = build_member_components(
        p.publication.service.sessions,
        p.settings,
        p.slack,
        p.config,
        clock=p.publication.service.catalog.clock,
    )
    with TestClient(app_for(p, True)) as client:
        headers = sign_in(client, p, PUBLIC_PATHS)
        query = {
            "name": current.source.name,
            "node_id": method.node_id,
            "expected_current": current.reference.model_dump(mode="json"),
        }
        response = read(client, PUBLIC_PATHS, headers, "current_usage", query)
        assert response.status_code == 200, response.text
        assert response.json()["owner_id"] == str(p.publication.actor.actor_id)
        assert not response.json()["admission_authorized"]
        assert response.json()["remaining_gpu_seconds"] is None
        for extra in ({"owner_id": str(uuid4())}, {"period_at": "2026-01-01T00:00:00Z"}):
            assert (
                read(client, PUBLIC_PATHS, headers, "current_usage", {**query, **extra}).status_code
                == 422
            )
        with p.publication.service.sessions.begin() as db:
            db.execute(delete(RoleBinding).where(RoleBinding.id == p.publication.binding))
        assert read(client, PUBLIC_PATHS, headers, "current_usage", query).status_code == 403


def member_usage_only(p, node):
    sessions = p.service.sessions
    with sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(p.actor.actor_id)))
        role = Role(id=str(uuid4()), name="own-policy-member")
        db.add(role)
        permission = db.scalar(select(Permission).where(Permission.name == "usage.read_own"))
        if permission is None:
            permission = Permission(id=str(uuid4()), name="usage.read_own")
            db.add(permission)
        db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(p.actor.actor_id),
                role_id=role.id,
                scope_type="node",
                scope_id=node,
            )
        )


def own_quota_actor(p):
    namespace = p.service.requirements.review.namespace
    with p.service.sessions() as db:
        identity = db.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == str(p.actor.actor_id),
                ExternalIdentity.provider == namespace.provider,
                ExternalIdentity.namespace == namespace.namespace,
            )
        )
        assert identity is not None
        return ExternalCommandActor(
            subject={
                "provider": namespace.provider,
                "namespace": namespace.namespace,
                "external_id": identity.external_id,
            },
            request_id="fixture-own-quota-tool",
        )


def test_member_own_policy_selected_only_and_revocation(publication, monkeypatch):
    from aris.modules.nova.own_policy_usage import _OwnSelectedSource

    p = publication
    method = CurrentUsageNode(
        node_id="node-a",
        expected_timing_fingerprint="c" * 64,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    seen = []

    def read_usage(actor, query):
        seen.append(query)
        return own_model_evidence(query, actor.actor_id, method)

    own = OwnPolicyUsageService(
        p.service.sessions,
        p.service.requirements.review.namespace,
        p.query.source.name,
        (method, method.model_copy(update={"node_id": "node-b"})),
        SimpleNamespace(model_totals=read_usage),
        clock=p.service.catalog.clock,
    )
    # Publication remains an explicit administrator action.
    assert publish(p, propose(p)).state == "succeeded"
    source = p.service.catalog.exact(p.actor, p.query.source)
    member_usage_only(p, method.node_id)
    assert own.accessible_nodes(p.actor) == ("node-a",)
    # The selected publication and its source must share the first snapshot.
    current = _OwnSelectedSource._current
    source_reader = _OwnSelectedSource._source
    checks = []
    binding_reads = []

    def counted(self, db, actor):
        checks.append((db, len(seen)))
        return current(self, db, actor)

    def read_bound(db, selected):
        binding_reads.append(db)
        return source_reader(db, selected)

    with monkeypatch.context() as patch:
        patch.setattr(_OwnSelectedSource, "_current", counted)
        patch.setattr(_OwnSelectedSource, "_source", staticmethod(read_bound))
        value = own.read(p.actor, "node-a")
    assert [count for _, count in checks] == [0, 1]
    assert binding_reads == [checks[0][0]]
    assert checks[0][0] is not checks[1][0]

    assert value.owner_id == p.actor.actor_id and value.source_version == p.query.source.version
    assert value.recorded_weighted_gpu_seconds is not None and value.limit is not None
    assert value.remaining_gpu_seconds is None and not value.admission_authorized
    assert (
        value.recorded_balance is not None and value.recorded_balance.owner_id == p.actor.actor_id
    )
    assert value.state == "recorded_below_limit"
    body = value.model_dump_json()
    external = own_quota_actor(p)
    assert own.read_external(external, "node-a").model_dump_json() == body
    runtime = build_functional_reads(quota=own)
    assert not runtime.manifest("vega").tools and not runtime.manifest("lyra").tools
    session = runtime.open_session("nova", external)
    result = session.invoke(ReadToolCall(name="nova.quota.mine", arguments={"node_id": "node-a"}))
    assert result.role_id == "nova" and result.facts == value.model_dump(mode="json")
    for extra in ({"owner_id": str(uuid4())}, {"source_version": 99}, {"period": "last_week"}):
        with pytest.raises(DomainError) as denied:
            session.invoke(
                ReadToolCall(name="nova.quota.mine", arguments={"node_id": "node-a", **extra})
            )
        assert denied.value.code == "TOOL_INPUT_INVALID"
    for secret in (
        "published_by",
        "command_id",
        "canonical_source",
        "approval",
        str(source.created_by),
    ):
        assert secret not in body
    with pytest.raises(DomainError) as denied:
        p.service.catalog.exact(p.actor, p.query.source)
    assert denied.value.status == 403
    with pytest.raises(DomainError) as denied:
        own.read(p.actor, "node-b")
    assert denied.value.status == 403
    assert "owner_id" not in seen[0].model_dump() and seen[0].snapshot is None

    # A changed selection between the two boundaries must still discard the result.
    def unselected_after_read(self, db, actor):
        result = counted(self, db, actor)
        return result if len(checks) == 1 else None

    checks.clear()
    with monkeypatch.context() as patch:
        patch.setattr(_OwnSelectedSource, "_current", unselected_after_read)
        with pytest.raises(DomainError) as stale:
            own.read(p.actor, "node-a")
    assert stale.value.code == "CONFLICT" and len(checks) == 2

    def revoke_then_read(actor, query):
        result = read_usage(actor, query)
        with p.service.sessions.begin() as db:
            db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(actor.actor_id)))
        return result

    own.usage = SimpleNamespace(model_totals=revoke_then_read)
    with pytest.raises(DomainError) as denied:
        own.read_external(external, "node-a")
    assert denied.value.status == 403


def test_member_own_policy_unselected_not_zero_and_workspace_bound(publication, monkeypatch):
    from aris.core.access.admin_schemas import IdentityNamespace

    p = publication
    method = CurrentUsageNode(
        node_id="node-a",
        expected_timing_fingerprint="c" * 64,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    usage = SimpleNamespace(
        model_totals=lambda *args: pytest.fail("No selected policy must not read usage")
    )
    member_usage_only(p, method.node_id)
    own = OwnPolicyUsageService(
        p.service.sessions,
        p.service.requirements.review.namespace,
        p.query.source.name,
        (method,),
        usage,
        clock=p.service.catalog.clock,
    )
    value = own.read(p.actor, method.node_id)
    assert value.state == "not_selected" and value.recorded_weighted_gpu_seconds is None
    assert value.limit is None and value.period is None
    external = own_quota_actor(p)
    assert own.read_external(external, method.node_id).model_dump_json() == value.model_dump_json()
    for field, changed in (("namespace", "TOTHER"), ("external_id", "UNOTREGISTERED")):
        with pytest.raises(DomainError) as denied:
            own.read_external(
                external.model_copy(
                    update={"subject": external.subject.model_copy(update={field: changed})}
                ),
                method.node_id,
            )
        assert denied.value.status == 403
    with pytest.raises(DomainError) as missing:
        own.read_external(external, "not-configured")
    assert missing.value.status == 404
    other = OwnPolicyUsageService(
        p.service.sessions,
        IdentityNamespace(provider="slack", namespace="TOTHER"),
        p.query.source.name,
        (method,),
        usage,
        clock=p.service.catalog.clock,
    )
    with pytest.raises(DomainError) as denied:
        other.read(p.actor, method.node_id)
    assert denied.value.status == 403
    original = own.read

    def detach_identity(actor, node):
        result = original(actor, node)
        with p.service.sessions.begin() as db:
            db.execute(
                update(ExternalIdentity)
                .where(ExternalIdentity.user_id == str(actor.actor_id))
                .values(external_id="UDETACHED")
            )
        return result

    monkeypatch.setattr(own, "read", detach_identity)
    with pytest.raises(DomainError) as detached:
        own.read_external(external, method.node_id)
    assert detached.value.status == 403


def test_member_own_policy_http_cookie_scope_and_admin_separation(policy_portal):
    p = policy_portal
    assert publish(p.publication, propose(p.publication)).state == "succeeded"
    history = p.config.policy_workspace.publication.review.approval.history.nodes[0]
    method = CurrentUsageNode(
        node_id=history.node_id,
        expected_timing_fingerprint=history.expected_timing_fingerprint,
        expected_posting_configuration_fingerprint="d" * 64,
    )
    p.config = p.config.model_copy(
        update={
            "workspace_overview": True,
            "policy_workspace": p.config.policy_workspace.model_copy(
                update={"current_usage_nodes": (method,)}
            ),
        }
    )
    p.graph = build_member_components(
        p.publication.service.sessions,
        p.settings,
        p.slack,
        p.config,
        clock=p.publication.service.catalog.clock,
    )
    with TestClient(app_for(p, True)) as client:
        headers = {**sign_in(client, p, PUBLIC_PATHS), "Accept": OWN_QUOTA_MEDIA_TYPE}
        member_usage_only(p.publication, method.node_id)
        response = client.post(
            PUBLIC_PATHS.account + "/general", json={"node_id": method.node_id}, headers=headers
        )
        assert response.status_code == 200, response.text
        assert (
            response.headers["vary"] == "Accept" and response.headers["cache-control"] == "no-store"
        )
        assert response.json()["owner_id"] == str(p.publication.actor.actor_id)
        assert p.graph.functional_reads is not None
        tool = p.graph.functional_reads.open_session(
            "nova",
            ExternalCommandActor(subject=p.config.user_tokens[0].subject, request_id="quota-tool"),
        ).invoke(ReadToolCall(name="nova.quota.mine", arguments={"node_id": method.node_id}))
        assert tool.facts == response.json()
        assert "publication" not in response.json() and "evidence" not in response.json()
        for extra in (
            {"owner_id": str(uuid4())},
            {"source_version": 2},
            {"start_at": "2026-01-01T00:00:00Z"},
        ):
            assert (
                client.post(
                    PUBLIC_PATHS.account + "/general",
                    json={"node_id": method.node_id, **extra},
                    headers=headers,
                ).status_code
                == 422
            )
        assert (
            client.post(
                PUBLIC_PATHS.account + "/general?node_id=node-b",
                json={"node_id": method.node_id},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.post(
                PUBLIC_PATHS.account + "/general",
                json={"node_id": method.node_id},
                headers={**headers, "X-CSRF-Token": "wrong"},
            ).status_code
            == 403
        )
        assert (
            read(
                client, PUBLIC_PATHS, {**headers, "Accept": POLICY_MEDIA_TYPE}, "status"
            ).status_code
            == 403
        )
        client.cookies.clear()
        assert (
            client.post(
                PUBLIC_PATHS.account + "/general", json={"node_id": method.node_id}, headers=headers
            ).status_code
            == 401
        )
