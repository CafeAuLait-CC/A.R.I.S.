"""Workflow suggestions preserve the original confirmed booking and current manifest boundary."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, func, select, update

from aris.core.access.schemas import AccessScope, ExternalSubject
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.modules.nova.models import Reservation
from aris.modules.vega.models import GpuDevice
from aris.plugins.booking_workflow import booking_manifest
from aris.plugins.handoff_signer import WorkflowHandoffSigner
from aris.plugins.registry_schemas import ChangeReadWorkflowState, SaveReadWorkflow
from tests.test_member_booking import BOOKING, prepare
from tests.test_member_portal_api import (
    MEMBER_TOKEN,
    NOW,
    WORKSPACE_MEDIA_TYPE,
    WORKSPACE_READ_PATH,
    issue,
    login,
    post,
    register,
)
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members
from tests.test_workflow_registry import context


def count(manager):
    with manager.sessions() as db:
        return db.scalar(select(func.count()).select_from(Reservation))


def suggestion(client, plugin="plugin.aris.quick_booking", **changes):
    catalog = post(
        client,
        WORKSPACE_READ_PATH,
        {"intent": "read_workflow_catalog"},
        accept=WORKSPACE_MEDIA_TYPE,
    )
    assert catalog.status_code == 200, catalog.text
    value = next(
        row for row in catalog.json()["workflows"] if row["manifest"]["plugin_id"] == plugin
    )
    parameters = dict(
        gpu_uuid="GPU-bookable-a",
        start="2026-11-19T13:00",
        end="2026-11-19T14:00",
        timezone="UTC",
        purpose="Only my reviewed workflow booking",
    )
    parameters.update(changes)
    return post(
        client,
        WORKSPACE_READ_PATH,
        {
            "intent": "read_workflow",
            "request": dict(
                plugin_id=plugin,
                version=value["manifest"]["version"],
                fingerprint=value["fingerprint"],
                parameters=parameters,
            ),
        },
        accept=WORKSPACE_MEDIA_TYPE,
    )


def execution(owner):
    return CommandExecution(
        actor_id=owner,
        command_id=uuid4(),
        request_id="fixture-booking-handoff",
        scope=AccessScope(type="node", id="node-a"),
    )


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_booking_workflow_requires_owner_confirmation_and_preserves_original_receipt(
    portal, monkeypatch
):
    app, graph, manager, admin = portal
    member = register(manager, admin)
    issue(manager, admin, member)
    prepare(manager, member, admin)
    handoffs = graph.portal.workflow_booking_handoffs
    assert handoffs is not None
    before = count(manager)
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)
        for changes in (
            {"owner_id": str(admin)},
            {"start": "2026-11-19T25:00"},
            {"start": "2026-11-01T01:30", "timezone": "America/New_York"},
            {"start": "2026-03-08T02:30", "timezone": "America/New_York"},
        ):
            response = suggestion(client, **changes)
            assert response.status_code == 422, response.text
        denied = suggestion(client, gpu_uuid="GPU-bookable-b")
        assert denied.status_code == 200 and not denied.json().get("reservation_proposals")
        assert count(manager) == before
        response = suggestion(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["state"] == "completed" and body["attempted_calls"] == 2
        proposal = body["reservation_proposals"][0]
        token = proposal["token"]
        grant = handoffs.signer.read(token)
        assert grant.owner_id == member and grant.node_id == "node-a" and grant.source.revision == 0
        assert (
            grant.reservation.start_at == NOW + timedelta(hours=1)
            and handoffs.signer.seal(grant) == token
        )
        assert proposal["preview"]["resource_label"]["index"] == 0
        assert grant.expires_at == NOW + timedelta(minutes=5) and count(manager) == before
        with manager.sessions.begin() as db:
            db.execute(
                update(GpuDevice)
                .where(GpuDevice.gpu_uuid == grant.reservation.gpu_uuid)
                .values(node_id="node-b")
            )
        with pytest.raises(DomainError) as moved, manager.sessions() as db:
            handoffs.scope(db, token)
        assert moved.value.code == "PLUGIN_CHANGED"
        with manager.sessions.begin() as db:
            db.execute(
                update(GpuDevice)
                .where(GpuDevice.gpu_uuid == grant.reservation.gpu_uuid)
                .values(node_id="node-a")
            )
        for wrong in (token + "x", token.split(".")[0] + "." + "0" * 64):
            with pytest.raises(DomainError):
                handoffs.signer.read(wrong)
        with pytest.raises(DomainError):
            WorkflowHandoffSigner(SecretStr("fixture-member-confirmation-key-123456789")).read(
                token
            )
        # The Core principal and the signed draft's owner must be the same current member.
        principal = manager.access.resolve_external(
            ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER")
        )
        assert principal is not None
        with pytest.raises(DomainError) as foreign, manager.sessions.begin() as db:
            handoffs.execute(db, execution(admin), principal, token)
        assert foreign.value.status == 403 and count(manager) == before
        pending = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reservation", "parameters": {"token": token}},
            "workflow-booking",
        )
        assert pending.status_code == 202, pending.text
        data = pending.json()["outcome"]
        review = client.get("/internal/commands/" + data["command_id"] + "/review").json()
        assert review["request"]["scope"] == {"type": "node", "id": "node-a"}
        assert graph.worker.run_once() is None and count(manager) == before
        confirmed = post(
            client,
            "/internal/commands/" + data["command_id"] + "/confirm",
            {"proof": data["proof"]},
            "workflow-booking-confirm",
        )
        assert confirmed.status_code == 202
        assert graph.worker.run_once().state == "succeeded" and count(manager) == before + 1
        with manager.sessions() as db:
            row = db.scalar(
                select(Reservation).where(Reservation.purpose == grant.reservation.purpose)
            )
            assert row.owner_id == str(member) and row.gpu_uuid == grant.reservation.gpu_uuid
        monkeypatch.setattr(handoffs, "clock", lambda: NOW + timedelta(minutes=6))
        duplicate = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reservation", "parameters": {"token": token}},
            "workflow-booking",
        )
        assert (
            duplicate.status_code == 200
            and duplicate.json()["outcome"]["command_id"] == data["command_id"]
        )
        with pytest.raises(DomainError) as expired, manager.sessions.begin() as db:
            handoffs.execute(db, execution(member), principal, token)
        assert expired.value.code == "PLUGIN_PROPOSAL_EXPIRED" and count(manager) == before + 1


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_changed_workflow_cannot_book_and_manifest_lock_serializes_save_with_disable(portal):
    app, graph, manager, admin = portal
    member = register(manager, admin)
    issue(manager, admin, member)
    prepare(manager, member, admin)
    handoffs = graph.portal.workflow_booking_handoffs
    registry = handoffs.registry
    template = booking_manifest()
    manifest = template.model_copy(
        update={
            "plugin_id": "plugin.fixture.booking",
            "provided_tools": ("plugin.fixture.booking.run",),
        }
    )
    with manager.sessions.begin() as db:
        registry.change(
            db,
            context(admin),
            SaveReadWorkflow(
                manifest_json=manifest.model_dump_json(),
                expected_revision=0,
                approved_permissions=manifest.permissions,
                enabled=True,
            ),
        )

    def change(revision, state):
        with manager.sessions.begin() as db:
            return registry.change(
                db,
                context(admin),
                ChangeReadWorkflowState(
                    plugin_id=manifest.plugin_id, expected_revision=revision, state=state
                ),
            )

    before = count(manager)
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)
        response = suggestion(client, manifest.plugin_id)
        assert response.status_code == 200, response.text
        token = response.json()["reservation_proposals"][0]["token"]
        pending = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reservation", "parameters": {"token": token}},
            "before-disable",
        ).json()["outcome"]
        change(1, "disabled")
        assert (
            post(
                client,
                "/internal/commands/" + pending["command_id"] + "/confirm",
                {"proof": pending["proof"]},
                "disabled-confirm",
            ).status_code
            == 202
        )
        assert graph.worker.run_once().state == "failed" and count(manager) == before
        change(2, "enabled")
        principal = manager.access.resolve_external(
            ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER")
        )
        assert principal is not None
        with pytest.raises(DomainError) as old, manager.sessions.begin() as db:
            handoffs.execute(db, execution(member), principal, token)
        assert old.value.code == "PLUGIN_CHANGED"
        response = suggestion(client, manifest.plugin_id)
        token = response.json()["reservation_proposals"][0]["token"]
        assert handoffs.signer.read(token).source.revision == 3

        def save():
            with manager.sessions.begin() as db:
                return handoffs.execute(db, execution(member), principal, token)

        engine = manager.sessions.kw["bind"]
        if engine.dialect.name == "postgresql":
            entered, release = Event(), Event()

            def pause(connection, cursor, statement, *args):
                if (
                    statement.lower().startswith("insert into reservations")
                    and not entered.is_set()
                ):
                    entered.set()
                    assert release.wait(5)

            event.listen(engine, "before_cursor_execute", pause)
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    saving = pool.submit(save)
                    try:
                        assert entered.wait(5), saving.result(timeout=1)
                        disabling = pool.submit(change, 3, "disabled")
                        assert not disabling.done()
                    finally:
                        release.set()
                    assert (
                        saving.result(timeout=5)["reservation"]["purpose"]
                        == "Only my reviewed workflow booking"
                    )
                    disabling.result(timeout=5)
            finally:
                release.set()
                event.remove(engine, "before_cursor_execute", pause)
        else:
            save()
            change(3, "disabled")
        assert count(manager) == before + 1
        with pytest.raises(DomainError) as disabled, manager.sessions.begin() as db:
            handoffs.execute(db, execution(member), principal, token)
        assert disabled.value.code == "PLUGIN_CHANGED"
