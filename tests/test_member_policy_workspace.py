from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.apps.composition.portal_policy import POLICY_PORTAL_COMMANDS
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.interfaces.policy.portal import POLICY_MEDIA_TYPE, PortalPolicyConfig
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.web_paths import INTERNAL_PATHS, PUBLIC_PATHS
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
    publication,
    publication_counts,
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
