from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.modules.nova.models import Reservation, ReservationEvent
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


def seed(manager, user, other):
    binding, role = str(uuid4()), str(uuid4())
    with manager.sessions.begin() as db:
        db.add(Role(id=role, name="fixture-reservation-owner"))
        db.flush()
        for name in ("reservation.mine", "reservation.cancel_own", "reservation.release_own"):
            permission = db.scalar(select(Permission).where(Permission.name == name))
            if permission is None:
                permission = Permission(id=str(uuid4()), name=name)
                db.add(permission)
                db.flush()
            db.add(RolePermission(role_id=role, permission_id=permission.id))
        db.add(
            RoleBinding(
                id=binding, user_id=str(user), role_id=role, scope_type="global", scope_id="*"
            )
        )
        ids = []
        for index, owner in enumerate((user, user, other, user)):
            rid = str(uuid4())
            ids.append(rid)
            start = NOW + timedelta(hours=1) if index != 1 else NOW - timedelta(hours=1)
            db.add(
                Reservation(
                    id=rid,
                    owner_id=str(owner),
                    gpu_uuid="fixture-gpu-" + str(index),
                    start_at=start,
                    end_at=start + timedelta(hours=2),
                    status="confirmed",
                    purpose="Portal test",
                    policy_version=None,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            db.flush()
            db.add(
                ReservationEvent(
                    id=str(uuid4()),
                    reservation_id=rid,
                    version=1,
                    event_type="reservation.created",
                    actor=str(owner),
                    occurred_at=NOW,
                    payload={},
                )
            )
    return ids, binding


def submit(client, rid, action, key, *, version=1):
    data = post(
        client,
        "/internal/commands",
        {
            "command": "reservation." + action,
            "parameters": {
                "reservation_id": rid,
                "expected_version": version,
                "reason": "Owner test from portal",
            },
        },
        key,
    )
    assert data.status_code == 202, data.text
    outcome = data.json()["outcome"]
    assert outcome["state"] == "awaiting_confirmation"
    return outcome


def confirm(client, outcome, key, *, expected_status=202):
    response = post(
        client,
        "/internal/commands/" + outcome["command_id"] + "/confirm",
        {"proof": outcome["proof"]},
        key,
    )
    assert response.status_code == expected_status, response.text
    return response


@pytest.mark.parametrize("portal", [{"own_reservation_changes": True}], indirect=True)
def test_portal_changes_use_original_confirmed_nova_commands_without_new_grants(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    with TestClient(app) as client:
        _, session = login(client, MEMBER_TOKEN)
        assert session["reservation_actions"] == []
        ids, _ = seed(manager, user, admin)
        assert client.get("/internal/members/session").json()["reservation_actions"] == [
            "cancel",
            "release",
        ]
        page = post(
            client,
            WORKSPACE_READ_PATH,
            {"intent": "personal_reservations", "limit": 10},
            accept=WORKSPACE_MEDIA_TYPE,
        )
        assert page.status_code == 200 and ids[2] not in page.text
        for rid, action, expected in (
            (ids[0], "cancel", "cancelled"),
            (ids[1], "release", "completed"),
        ):
            outcome = submit(client, rid, action, action)
            with manager.sessions() as db:
                assert db.get(Reservation, rid).status == "confirmed"
                assert (
                    db.scalar(
                        select(func.count())
                        .select_from(ReservationEvent)
                        .where(ReservationEvent.reservation_id == rid)
                    )
                    == 1
                )
            confirm(client, outcome, action + "-confirm")
            assert components.worker.run_once().state == "succeeded"
            with manager.sessions() as db:
                assert db.get(Reservation, rid).status == expected
                assert (
                    db.scalar(
                        select(func.count())
                        .select_from(ReservationEvent)
                        .where(ReservationEvent.reservation_id == rid)
                    )
                    == 2
                )
            # Confirmation replay cannot apply a second domain change.
            replay = confirm(client, outcome, action + "-confirm", expected_status=200)
            assert replay.json()["duplicate"] is True
            components.worker.run_once()
            with manager.sessions() as db:
                assert (
                    db.scalar(
                        select(func.count())
                        .select_from(ReservationEvent)
                        .where(ReservationEvent.reservation_id == rid)
                    )
                    == 2
                )


@pytest.mark.parametrize("portal", [{"own_reservation_changes": True}], indirect=True)
def test_portal_reservation_confirmation_cannot_bypass_owner_version_or_current_grants(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    ids, binding = seed(manager, user, admin)
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)
        for rid, version, code in ((ids[2], 1, "NOT_FOUND"), (ids[0], 2, "CONFLICT")):
            outcome = submit(client, rid, "cancel", rid, version=version)
            confirm(client, outcome, rid + "-confirm")
            result = components.worker.run_once()
            assert result.state == "failed" and result.code == code
        pending = submit(client, ids[3], "cancel", "revoke")
        confirm(client, pending, "revoke-confirm")
        with manager.sessions.begin() as db:
            db.execute(delete(RoleBinding).where(RoleBinding.id == binding))
        assert client.get("/internal/members/session").json()["reservation_actions"] == []
        assert components.worker.run_once().state == "failed"
        with manager.sessions() as db:
            assert all(db.get(Reservation, rid).status == "confirmed" for rid in ids)
            assert db.scalar(select(func.count()).select_from(ReservationEvent)) == 4
