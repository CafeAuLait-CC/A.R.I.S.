from datetime import timedelta
from uuid import uuid4, uuid5

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
)
from aris.core.access.member_repo import MemberRepository
from aris.core.access.member_schemas import EditMember
from aris.core.access.models import Role, RoleBinding
from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.sessions import secret_digest
from aris.core.contracts import DomainError
from aris.interfaces.commands.auth import UserTokenBinding
from aris.interfaces.members.api import COOKIE
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.usage.activity_service import ActivityPreviewConfig
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.vega.models import Node
from tests.conftest import AGENT_TOKEN
from tests.test_historical_usage_facts import owner, ownership
from tests.test_member_portal_core import (
    ADMIN_TOKEN,
    GLOBAL,
    MEMBER_TOKEN,
    NOW,
    apply,
    issue,
    register,
)
from tests.test_member_portal_core import members as members
from tests.test_recorded_usage import measured
from tests.test_resource_telemetry import put, resource_batch

ORIGIN = "http://testserver"
WORKSPACE_READ_PATH = "/internal/members/general"


@pytest.fixture
def portal(members, settings, request):
    manager, admin, subject, clock = members
    with manager.sessions.begin() as session:
        for node, agent in (("node-a", "agent-a"), ("node-b", "agent-b")):
            session.add(
                Node(
                    id=node,
                    agent_id=agent,
                    hostname="fixture.local",
                    agent_version="fixture",
                    last_seq=0,
                    observed_at=NOW,
                    received_at=NOW,
                )
            )
    config = MemberRuntimeConfig(
        namespace=manager.administration.namespace,
        node_ids=("node-a", "node-b"),
        origin=ORIGIN,
        user_tokens=(UserTokenBinding(subject=subject, token=SecretStr(ADMIN_TOKEN)),),
        confirmation_key=SecretStr("fixture-member-confirmation-key-123456789"),
        workspace_overview=getattr(request, "param", False) is True
        or (
            isinstance(getattr(request, "param", False), dict)
            and request.param.get("own_reservation_changes", False)
        ),
        **(request.param if isinstance(getattr(request, "param", False), dict) else {}),
        activity_preview=ActivityPreviewConfig(
            sources=(
                {"node_id": "node-a", "agent_id": "agent-a"},
                {"node_id": "node-b", "agent_id": "agent-b"},
            ),
            rule={"source_ref": "fixture-member-diagnostic", "max_gap_seconds": 45},
            hardware_metrics=True,
        ),
    )
    slack = SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token="")
    components = build_member_components(
        manager.sessions, settings, slack, config, clock=lambda: clock[0]
    )
    app = create_app(
        settings,
        slack,
        user_commands=components.portal.commands,
        usage_history=components.portal.usage,
        member_portal=components.portal,
        functional_reads=components.functional_reads,
    )
    return app, components, manager, admin


def login(client, token=ADMIN_TOKEN, remember=True):
    response = client.post(
        "/internal/members/login",
        json={"credential": token, "remember": remember},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    view = client.get("/internal/members/session")
    assert view.status_code == 200, view.text
    return response, view.json()


def post(client, path, body, key=None, *, accept="application/json"):
    csrf = client.get("/internal/members/session").json()["csrf_token"]
    return client.post(
        path,
        json=body,
        headers={
            "Origin": ORIGIN,
            "X-CSRF-Token": csrf,
            "Accept": accept,
            **({"Idempotency-Key": key} if key else {}),
        },
    )


def perform(client, components, command, parameters, key):
    submitted = post(
        client, "/internal/commands", {"command": command, "parameters": parameters}, key
    )
    assert submitted.status_code == 202, submitted.text
    outcome = submitted.json()["outcome"]
    cid = outcome["command_id"]
    confirmed = post(
        client,
        "/internal/commands/" + cid + "/confirm",
        {"proof": outcome["proof"]},
        key + "-confirm",
    )
    assert confirmed.status_code == 202, confirmed.text
    result = components.worker.run_once()
    assert result.state == "succeeded", result
    return client.get("/internal/commands/" + cid + "/review").json()


def window():
    return {
        "kind": "utc",
        "start_at": (NOW - timedelta(days=7)).isoformat(),
        "end_at": NOW.isoformat(),
        "timezone": "UTC",
    }


def test_browser_cookie_restores_without_reentering_credential_and_logout_revokes(
    portal, monkeypatch
):
    app, components, _, _ = portal
    assert set(components.worker.commands.commands) == {
        "identity.manage_members",
        "identity.edit_own_profile",
    }
    with TestClient(app) as client:
        assert (
            client.post("/internal/members/workspace", headers={"Origin": ORIGIN}).status_code
            == 404
        )
        response, view = login(client)
        assert not view["workspace_overview_available"]
        assert (
            post(
                client,
                WORKSPACE_READ_PATH,
                {"intent": "workspace_brief", "node_id": "node-a"},
                accept=WORKSPACE_MEDIA_TYPE,
            ).status_code
            == 404
        )
        cookie = response.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Max-Age=604800" in cookie
        token = client.cookies[COOKIE]
        assert token not in response.text and ADMIN_TOKEN not in view.__repr__()
        assert client.get("/internal/members/ui").status_code == 200
        assert client.get("/internal/members/session").json()["actor"]["role"] == "admin"
        usage_page = client.get("/internal/usage/ui")
        assert usage_page.status_code == 200
        assert 'data-member-sessions="true"' in usage_page.text
        assert usage_page.text == client.get("/internal/members/ui").text
        assert 'id="connect-panel"' not in usage_page.text
        heading = usage_page.text.split("</header>", 1)[0]
        assert 'id="workbench-nav"' in heading
        assert 'href="/internal/members/ui#profile"' in heading
        assert 'id="workbench-management" class="workbench-nav-group" hidden' in heading
        assert 'id="workbench-admin" hidden' in heading
        assert 'hidden id="policy-tab" data-view="policy" data-group="管理"' in heading
        assert 'id="connect-panel"' not in heading
        assert (
            post(client, "/internal/usage/session", None).json()["credential_mode"]
            == "member_session"
        )
        assert post(client, "/internal/members/logout", {}).status_code == 200
        assert client.get("/internal/members/session").status_code == 401
        with pytest.raises(DomainError):
            components.portal.login.current(token)
        login(client)
        current_token = client.cookies[COOKIE]
        summary = components.portal.accounts.summary

        def revoked_during_navigation(user_id):
            result = summary(user_id)
            components.portal.login.logout(current_token)
            return result

        monkeypatch.setattr(components.portal.accounts, "summary", revoked_during_navigation)
        assert client.get("/internal/members/session").status_code == 401


def test_cookie_requests_require_exact_origin_csrf_and_one_credential(portal):
    app, _, _, _ = portal
    with TestClient(app) as client:
        rejected = client.post(
            "/internal/members/login", json={"credential": ADMIN_TOKEN, "remember": True}
        )
        assert rejected.status_code == 403
        _, view = login(client)
        assert (
            client.post(
                "/internal/members/directory", json={}, headers={"Origin": ORIGIN}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/internal/members/directory",
                json={},
                headers={"Origin": "http://attacker.test", "X-CSRF-Token": view["csrf_token"]},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/internal/members/directory",
                json={},
                headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong"},
            ).status_code
            == 403
        )
        assert post(client, "/internal/members/directory", {}).status_code == 200
        assert (
            client.get(
                "/internal/members/session", headers={"Authorization": "Bearer " + ADMIN_TOKEN}
            ).status_code
            == 401
        )
        raw = client.cookies[COOKIE]
        assert (
            client.get(
                "/internal/members/session",
                headers={"Cookie": COOKIE + "=" + raw + "; " + COOKIE + "=" + raw},
            ).status_code
            == 401
        )


def test_multiple_new_members_register_in_one_confirmed_batch_with_default_member_role(portal):
    app, components, manager, admin = portal
    with TestClient(app) as client:
        _, view = login(client)
        changes = [
            {
                "type": "register_identity",
                "subject": {"provider": "slack", "namespace": "TDEMO", "external_id": name},
                "profile": {"display_name": name, "timezone": "UTC"},
                "mappings": [{"node_id": "node-a", "os_username": name.lower()}],
            }
            for name in ("UONE", "UTWO")
        ]
        result = perform(
            client,
            components,
            "identity.manage_members",
            {
                "expected_revision": view["actor"]["directory_revision"],
                "reason": "Register two lab members",
                "changes": changes,
            },
            "batch-register",
        )
        assert result["outcome"]["state"] == "succeeded"
        page = post(client, "/internal/members/directory", {}).json()
        assert len(page["directory"]["members"]) == 3
        assert [access["role"] for access in page["access"]].count("member") == 2
        target = next(
            row["user_id"] for row in page["directory"]["members"] if row["external_id"] == "UONE"
        )
        rejected = post(
            client,
            "/internal/commands",
            {
                "command": "identity.manage_members",
                "parameters": {
                    "expected_revision": page["directory"]["revision"],
                    "reason": "Reject a node credential reused as a personal credential",
                    "changes": [
                        {
                            "type": "issue_login_credential",
                            "user_id": target,
                            "token_digest": secret_digest(AGENT_TOKEN),
                            "expected_generation": None,
                        }
                    ],
                },
            },
            "reserved-node-credential",
        )
        assert (
            rejected.status_code == 422 and rejected.json()["error"]["code"] == "VALIDATION_ERROR"
        )


def test_member_can_edit_only_their_profile_through_the_confirmed_command(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    with TestClient(app) as client:
        _, view = login(client, MEMBER_TOKEN)
        assert view["actor"]["role"] == "member"
        for injected in ({"user_id": str(admin)}, {"role": "admin"}, {"status": "active"}):
            request = {
                "expected_revision": view["actor"]["directory_revision"],
                "profile": {"display_name": "Member renamed", "timezone": "Europe/London"},
                **injected,
            }
            assert (
                post(
                    client,
                    "/internal/commands",
                    {"command": "identity.edit_own_profile", "parameters": request},
                    "invalid-" + next(iter(injected)),
                ).status_code
                == 422
            )
        result = perform(
            client,
            components,
            "identity.edit_own_profile",
            {
                "expected_revision": view["actor"]["directory_revision"],
                "profile": {"display_name": "Member renamed", "timezone": "Europe/London"},
            },
            "self-profile",
        )
        assert result["outcome"]["state"] == "succeeded"
        current = client.get("/internal/members/session").json()["actor"]
        assert (
            current["user_id"] == str(user)
            and current["display_name"] == "Member renamed"
            and current["role"] == "member"
        )
        assert post(client, "/internal/members/directory", {}).status_code == 403


@pytest.mark.parametrize("portal", [True], indirect=True)
def test_general_response_is_anonymous_while_own_queries_exclude_other_users(portal, monkeypatch):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    first = measured(owner_id=user)
    second = measured(previous=first, owner_id=admin, start=40, end=100)
    from tests.test_ledger_segments import raw_append

    original = UsageLedgerHead(node_id="node-a", revision=0)
    one = raw_append(components.portal.usage.history, first, original)
    raw_append(components.portal.usage.history, second, one)
    payload = ownership(resource_batch(), [owner(username="other-private-linux-user")])
    payload["resources"]["disks"] = {
        "observed_at": payload["observed_at"],
        "quality": "ok",
        "volumes": [
            {
                "device_id": "8:1",
                "source": "/dev/private-disk",
                "fs_type": "ext4",
                "mount_points": ["/mnt/data"],
                "quality": "ok",
                "total_bytes": 1000,
                "used_bytes": 700,
                "available_bytes": 250,
            }
        ],
    }
    with TestClient(app) as client:
        assert put(client, payload).status_code == 200
        login(client, MEMBER_TOKEN)
        result = post(
            client,
            "/internal/members/general",
            {"node_id": "node-a", "window": window(), "include_days": True},
        )
        assert result.status_code == 200, result.text
        assert result.json()["recorded_usage"]["recorded_microseconds"] == 90000000
        days = result.json()["recorded_usage"]["days"]
        assert len(days) == 8
        assert [day for day in days if day["recorded_microseconds"]] == [
            {"date": "2026-11-16", "recorded_microseconds": 90000000}
        ]
        hardware = result.json()["hardware"]
        assert hardware["system_observed_at"] is not None
        assert hardware["system_freshness"] in {"CURRENT", "STALE"}
        assert "heartbeat_at" in hardware
        assert hardware["disks"] == [
            {"mount_points": ["/mnt/data"], "total_bytes": 1000, "used_bytes": 700}
        ]
        assert not any(
            value in result.text
            for value in (
                "other-private-linux-user",
                "/dev/private-disk",
                "owner_id",
                "username",
                "identity_id",
                str(admin),
                str(user),
            )
        )
        own = post(
            client,
            "/internal/usage/query",
            {"node_id": "node-a", "mode": "mine", "window": window()},
        )
        assert own.status_code == 200, own.text
        assert own.json()["report"]["recorded_microseconds"] == 30000000
        assert str(admin) not in own.text
        with monkeypatch.context() as patch:

            def unavailable(*args, **kwargs):
                raise OperationalError("fixture statement", {}, Exception("private driver details"))

            patch.setattr(components.portal.general_usage, "total", unavailable)
            failed = post(
                client,
                "/internal/members/general",
                {"node_id": "node-a", "window": window(), "include_days": True},
            )
            assert failed.status_code == 503
            assert failed.json()["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
            assert "private driver details" not in failed.text
            separate = post(
                client,
                "/internal/members/general",
                {"intent": "hardware", "node_id": "node-a"},
                accept=WORKSPACE_MEDIA_TYPE,
            )
            assert separate.status_code == 200, separate.text
            assert separate.json()["tool"] == "vega.hardware.general"
            assert separate.json()["role_id"] == "vega"
            assert separate.json()["facts"] == hardware


def test_retention_status_is_explicit_admin_only_and_does_not_claim_worker_health(
    portal, monkeypatch
):
    from aris.interfaces.members.api import RETENTION_MEDIA_TYPE
    from aris.interfaces.members.retention_status import RetentionStatusReader
    from aris.modules.lyra.week_retention_work_schemas import (
        RetentionStatusBinding,
        RetentionStep,
        WeekRetentionRequest,
    )
    from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService

    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    plan = uuid4()
    source = {"node_id": "node-a", "agent_id": "agent-a"}
    bindings = (RetentionStatusBinding(source=source, plan_ids=(plan,), automatic_configured=True),)
    reader = RetentionStatusReader(manager.sessions, bindings, clock=lambda: NOW)
    components.portal.retention_status = reader
    work = WeekRetentionWorkService(manager.sessions, (plan,), enabled=True, clock=lambda: NOW)
    request = WeekRetentionRequest(
        plan_id=plan,
        source=source,
        week=NOW.date() - timedelta(days=NOW.weekday()),
        definition_fingerprint="a" * 64,
        report_fingerprint="b" * 64,
    )
    work.register(request)
    claim = work.claim()
    assert work.finish(
        claim,
        RetentionStep(
            state="waiting",
            stage="payloads",
            next_due_at=NOW + timedelta(days=7),
            reason="WAITING_SUCCESSOR_CONTEXT",
            detail={"proof_day_index": 7},
        ),
    )
    query = {"node_id": "node-a", "window": window()}
    with TestClient(app) as client:
        payload = resource_batch()
        assert put(client, payload).status_code == 200
        login(client)
        assert client.get("/internal/members/session").json()["retention_status_available"]
        with monkeypatch.context() as patch:
            patch.setattr(reader, "read", lambda _: pytest.fail("Collapsed status must not read"))
            assert post(client, "/internal/members/general", query).json()["retention"] is None
        response = post(client, "/internal/members/general", {**query, "include_retention": True})
        assert response.status_code == 200, response.text
        status = response.json()["retention"]
        assert status["automatic_configured"] is True and status["state"] == "available"
        assert status["jobs"][0]["reason"] == "WAITING_SUCCESSOR_CONTEXT"
        assert status["jobs"][0]["report_id"] == str(uuid5(plan, request.week.isoformat()))
        assert status["jobs"][0]["proof_days_completed"] == 7
        assert status["jobs"][0]["maintenance"] == []
        observed = payload["observed_at"].replace("+00:00", "Z")
        assert status["storage"] == {
            "retained_payloads": "1",
            "retired_payloads": "0",
            "earliest_observed_at": observed,
            "latest_observed_at": observed,
        }
        assert not any(value in response.text for value in (str(plan), "aaaaaa", "bbbbbb"))

        def dedicated(node):
            return post(
                client, "/internal/members/general", {"node_id": node}, accept=RETENTION_MEDIA_TYPE
            )

        with monkeypatch.context() as patch:

            def offline(*args, **kwargs):
                raise AssertionError("Retention must not read hardware or current-week usage")

            patch.setattr(components.portal.general_usage, "total", offline)
            patch.setattr(components.portal.hardware, "resource_status", offline)
            response = dedicated("node-a")
            assert response.status_code == 200 and response.json() == status
            assert response.headers["content-type"] == RETENTION_MEDIA_TYPE
            assert "Accept" in response.headers["vary"]
            assert dedicated("node-b").status_code == 404
            assert dedicated("unknown").status_code == 403
            assert (
                post(
                    client, "/internal/members/general", query, accept=RETENTION_MEDIA_TYPE
                ).status_code
                == 422
            )
        with monkeypatch.context() as patch:

            def unavailable(_):
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture metadata unavailable", 503)

            patch.setattr(reader.archive, "retention_storage", unavailable)
            partial = post(
                client, "/internal/members/general", {**query, "include_retention": True}
            )
            assert partial.status_code == 200
            assert partial.json()["retention"]["storage"] is None
            assert partial.json()["retention"]["jobs"] == status["jobs"]
        empty = post(
            client,
            "/internal/members/general",
            {**query, "node_id": "node-b", "include_retention": True},
        )
        assert empty.status_code == 200 and empty.json()["retention"] is None
        login(client, MEMBER_TOKEN)
        assert not client.get("/internal/members/session").json()["retention_status_available"]
        assert client.get("/internal/members/session").json()["retention_nodes"] == []
        with monkeypatch.context() as patch:
            patch.setattr(reader, "read", lambda node: pytest.fail("Members cannot read retention"))
            assert dedicated("node-a").status_code == 403
        denied = post(client, "/internal/members/general", {**query, "include_retention": True})
        assert denied.status_code == 403
        assert post(client, "/internal/members/general", query).status_code == 200


def test_retention_status_source_mismatch_is_unavailable_without_exposing_other_work(portal):
    from aris.interfaces.members.retention_status import RetentionStatusReader
    from aris.modules.lyra.week_retention_work_schemas import (
        RetentionStatusBinding,
        WeekRetentionRequest,
    )
    from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService

    _, _, manager, _ = portal
    plan = uuid4()
    binding = RetentionStatusBinding(
        source={"node_id": "node-a", "agent_id": "agent-a"}, plan_ids=(plan,)
    )
    reader = RetentionStatusReader(manager.sessions, (binding,), clock=lambda: NOW)
    empty = reader.read("node-a")
    assert empty.state == "available" and empty.jobs == ()
    assert not empty.automatic_configured
    work = WeekRetentionWorkService(manager.sessions, (plan,), enabled=True, clock=lambda: NOW)
    work.register(
        WeekRetentionRequest(
            plan_id=plan,
            source={"node_id": "node-b", "agent_id": "agent-b"},
            week=NOW.date() - timedelta(days=NOW.weekday()),
            definition_fingerprint="a" * 64,
            report_fingerprint="b" * 64,
        )
    )
    result = reader.read("node-a")
    assert result.state == "unavailable" and result.jobs == ()
    assert reader.read("not-configured") is None


@pytest.mark.parametrize("portal", [True], indirect=True)
def test_workspace_reads_use_only_the_current_member_session(portal):
    from tests.test_ledger_segments import raw_append

    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    first = measured(owner_id=user)
    head = raw_append(
        components.portal.usage.history, first, UsageLedgerHead(node_id="node-a", revision=0)
    )
    raw_append(
        components.portal.usage.history,
        measured(previous=first, owner_id=admin, start=40, end=100),
        head,
    )
    payload = {"intent": "workspace_brief", "node_id": "node-a", "period": "week"}
    with TestClient(app) as client:
        assert (
            client.post(
                WORKSPACE_READ_PATH,
                json=payload,
                headers={"Origin": ORIGIN, "Accept": WORKSPACE_MEDIA_TYPE},
            ).status_code
            == 401
        )
        login(client, MEMBER_TOKEN)
        assert (
            client.post(
                WORKSPACE_READ_PATH,
                json=payload,
                headers={"Origin": ORIGIN, "Accept": WORKSPACE_MEDIA_TYPE},
            ).status_code
            == 403
        )
        assert post(client, WORKSPACE_READ_PATH, payload).status_code == 422
        ordinary = post(client, WORKSPACE_READ_PATH, {"node_id": "node-a", "window": window()})
        assert ordinary.status_code == 200 and "sections" not in ordinary.json()
        assert str(admin) not in ordinary.text
        response = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith(WORKSPACE_MEDIA_TYPE)
        assert response.headers["vary"] == "Accept"
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert data["request_id"] == response.headers["x-request-id"]
        hardware, usage, reservations = data["sections"]
        assert hardware["facts"]["node_id"] == "node-a"
        assert usage["facts"]["recorded_microseconds"] == 30_000_000
        assert usage["facts"]["total_usage_microseconds"] is None
        assert reservations == {"tool": "nova.reservations.mine", "reason": "access_denied"}
        assert str(admin) not in response.text
        catalog = post(
            client,
            WORKSPACE_READ_PATH,
            {"intent": "read_workflow_catalog"},
            accept=WORKSPACE_MEDIA_TYPE,
        )
        assert catalog.status_code == 200, catalog.text
        selected = next(
            item
            for item in catalog.json()["workflows"]
            if item["manifest"]["plugin_id"] == "plugin.aris.personal_overview"
        )
        workflow = {
            "intent": "read_workflow",
            "request": {
                "plugin_id": selected["manifest"]["plugin_id"],
                "version": selected["manifest"]["version"],
                "fingerprint": selected["fingerprint"],
                "parameters": {"node_id": "node-a"},
            },
        }
        facts = post(client, WORKSPACE_READ_PATH, workflow, accept=WORKSPACE_MEDIA_TYPE)
        assert facts.status_code == 200, facts.text
        assert facts.json()["tasks"][1]["fact"]["facts"]["recorded_microseconds"] == 30_000_000
        assert facts.json()["tasks"][2]["state"] == "access_denied"
        assert str(admin) not in facts.text
        forged = {
            **workflow,
            "request": {
                **workflow["request"],
                "parameters": {"node_id": "node-a", "owner_id": str(admin)},
            },
        }
        assert (
            post(client, WORKSPACE_READ_PATH, forged, accept=WORKSPACE_MEDIA_TYPE).status_code
            == 422
        )
        stale = {**workflow, "request": {**workflow["request"], "fingerprint": "0" * 64}}
        assert (
            post(client, WORKSPACE_READ_PATH, stale, accept=WORKSPACE_MEDIA_TYPE).status_code == 409
        )
        for invalid in (
            {**payload, "owner_id": str(admin)},
            {**payload, "intent": "create_reservation"},
        ):
            assert (
                post(client, WORKSPACE_READ_PATH, invalid, accept=WORKSPACE_MEDIA_TYPE).status_code
                == 422
            )
        assert (
            post(
                client,
                WORKSPACE_READ_PATH,
                {"intent": "hardware", "node_id": "elsewhere"},
                accept=WORKSPACE_MEDIA_TYPE,
            ).status_code
            == 403
        )
        assert post(client, "/internal/members/logout", {}).status_code == 200
        assert (
            client.post(
                WORKSPACE_READ_PATH,
                json=payload,
                headers={"Origin": ORIGIN, "Accept": WORKSPACE_MEDIA_TYPE},
            ).status_code
            == 401
        )


def test_member_cannot_use_legacy_read_all_binding_for_any_detail_endpoint(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    manager.administration.apply(
        AdministrationContext(
            actor_id=admin, request_id="legacy-all", reason="Fixture legacy permission"
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="legacy-all", permissions=("usage.read_all",)),
                BindRole(user_id=user, role_name="legacy-all", scope=GLOBAL, present=True),
            )
        ),
    )
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)
        session = post(client, "/internal/usage/session", None).json()
        assert all(node["mine"] and not node["node"] for node in session["nodes"])
        query = {"node_id": "node-a", "mode": "node", "window": window()}
        selections = [
            ("/query", query),
            ("/export", {**query, "snapshot": {"node_id": "node-a", "revision": 0}}),
            ("/report", {**query, "snapshot": {"node_id": "node-a", "revision": 0}}),
            (
                "/groups/query",
                {"node_ids": ["node-a", "node-b"], "mode": "node", "window": window()},
            ),
            ("/snapshots/query", query),
            ("/weekly/query", query),
            ("/weekly/plans", {"node_id": "node-a", "mode": "node"}),
            ("/activity/query", {"node_id": "node-a", "max_messages": 128}),
        ]
        for path, payload in selections:
            denied = post(client, "/internal/usage" + path, payload)
            assert denied.status_code == 403, (path, denied.text)
        for accept in ("text/csv", "text/html"):
            denied = post(
                client,
                "/internal/usage/snapshots/read",
                {"node_id": "node-a", "mode": "node", "id": str(uuid4())},
                accept=accept,
            )
            assert denied.status_code == 403


def test_role_downgrade_retains_unrelated_business_role_and_removes_full_statistics(portal):
    _, _, manager, admin = portal
    user = register(manager, admin)
    manager.administration.catalog = manager.administration.catalog | {"reservation.create_own"}
    manager.administration.apply(
        AdministrationContext(
            actor_id=admin,
            request_id="fixture-extra",
            reason="Keep the existing reservation access",
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="booking", permissions=("reservation.create_own",)),
                BindRole(
                    user_id=user,
                    role_name="booking",
                    scope=AccessScope(type="node", id="node-a"),
                    present=True,
                ),
                DefineRole(name="legacy-all", permissions=("usage.read_all",)),
                BindRole(user_id=user, role_name="legacy-all", scope=GLOBAL, present=True),
                BindRole(
                    user_id=user,
                    role_name="member",
                    scope=AccessScope(type="node", id="node-a"),
                    present=True,
                ),
                BindRole(
                    user_id=user,
                    role_name="admin",
                    scope=AccessScope(type="node", id="node-a"),
                    present=True,
                ),
            )
        ),
    )
    with manager.sessions() as session:
        bindings = MemberRepository(session).bindings(str(user))
        previous_ids = {
            (name, kind, scope): identifier
            for identifier, name, kind, scope in session.execute(
                select(RoleBinding.id, Role.name, RoleBinding.scope_type, RoleBinding.scope_id)
                .join(Role, Role.id == RoleBinding.role_id)
                .where(RoleBinding.user_id == str(user))
            )
        }
    revoked = manager.summaries(admin, (user,))[0].revoked_when_member
    assert {(binding.role_name, binding.scope.type) for binding in revoked} == {
        ("legacy-all", "global"),
        ("admin", "node"),
        ("member", "node"),
    }
    apply(manager, admin, [EditMember(user_id=user, role="member", previous_bindings=bindings)])
    manager.access.require_permission(
        AccessRequest(
            user_id=user,
            permission="reservation.create_own",
            scope=AccessScope(type="node", id="node-a"),
        )
    )
    with pytest.raises(DomainError):
        manager.access.require_permission(
            AccessRequest(user_id=user, permission="usage.read_all", scope=GLOBAL)
        )
    assert {binding.role_name for binding in manager.summaries(admin, (user,))[0].bindings} == {
        "member",
        "booking",
    }
    with manager.sessions() as session:
        remaining_ids = {
            (name, kind, scope): identifier
            for identifier, name, kind, scope in session.execute(
                select(RoleBinding.id, Role.name, RoleBinding.scope_type, RoleBinding.scope_id)
                .join(Role, Role.id == RoleBinding.role_id)
                .where(RoleBinding.user_id == str(user))
            )
        }
    assert remaining_ids == {
        key: previous_ids[key] for key in (("member", "global", "*"), ("booking", "node", "node-a"))
    }
