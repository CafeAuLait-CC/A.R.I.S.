from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from aris.interfaces.members.node_access import NODE_ACCESS_MEDIA_TYPE
from aris.modules.vega.models import GpuDevice, Node
from tests.test_member_booking import BOOKING
from tests.test_member_portal_api import MEMBER_TOKEN, NOW, issue, login, perform, post, register
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members
from tests.test_public_member_portal import ORIGIN as PUBLIC_ORIGIN
from tests.test_public_member_portal import login as public_login
from tests.test_public_member_portal import post as public_post
from tests.test_public_member_portal import public_portal as public_portal

ENABLED = {
    **BOOKING,
    "node_reservation_access": True,
    "worker_limits": {
        "lock_timeout_ms": 1000,
        "statement_timeout_ms": 4000,
        "transaction_timeout_ms": 20000,
        "lease_seconds": 45,
        "max_attempts": 3,
        "retry_base_seconds": 1,
    },
}


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_cookie_admin_node_grant_enables_booking_and_revocation_keeps_own_cancel(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    with manager.sessions.begin() as db:
        for short in ("a", "b"):
            db.execute(
                update(Node)
                .where(Node.id == "node-" + short)
                .values(
                    last_seq=12,
                    telemetry_at=NOW,
                    telemetry_received_at=NOW,
                    telemetry_seq=11,
                    collector_status="ok",
                    collector_health_at=NOW,
                )
            )
            db.add(
                GpuDevice(
                    gpu_uuid="GPU-bookable-" + short,
                    node_id="node-" + short,
                    index=0,
                    model="Fixture A6000",
                    memory_total_mib=49152,
                    memory_used_mib=0,
                    utilization_percent=0,
                    temperature_c=35,
                    present=True,
                )
            )
    with TestClient(app) as client:
        _, current = login(client)
        assert current["node_reservation_access_available"]

        def read():
            value = post(
                client,
                "/internal/members/general",
                {"user_ids": [str(user)]},
                accept=NODE_ACCESS_MEDIA_TYPE,
            )
            assert value.status_code == 200, value.text
            return value.json()

        def parameters(nodes):
            value = read()
            member = value["members"][0]
            return {
                "expected_revision": value["revision"],
                "policy_fingerprint": value["policy_fingerprint"],
                "changes": [
                    {
                        "user_id": str(user),
                        "node_ids": nodes,
                        "expected_fingerprint": member["fingerprint"],
                    }
                ],
            }

        initial = read()
        assert not any(v["selected"] for v in initial["members"][0]["nodes"])
        assert (
            post(
                client,
                "/internal/members/general",
                {"user_ids": [str(user), str(user)]},
                accept=NODE_ACCESS_MEDIA_TYPE,
            ).status_code
            == 422
        )
        grant = parameters(["node-a"])
        _, member_session = login(client, MEMBER_TOKEN)
        assert not member_session["node_reservation_access_available"]
        assert member_session["reservation_booking"]["create_nodes"] == []
        assert (
            post(
                client,
                "/internal/members/general",
                {"user_ids": [str(user)]},
                accept=NODE_ACCESS_MEDIA_TYPE,
            ).status_code
            == 403
        )
        assert (
            post(
                client,
                "/internal/commands",
                {"command": "identity.manage_node_reservations", "parameters": grant},
                "member-denied-node-change",
            ).status_code
            == 403
        )
        login(client)
        perform(client, components, "identity.manage_node_reservations", grant, "admin-grant-node")
        _, member_session = login(client, MEMBER_TOKEN)
        assert member_session["actor"]["role"] == "member" and member_session[
            "reservation_booking"
        ]["create_nodes"] == ["node-a"]
        assert member_session["reservation_booking"]["extend_nodes"] == ["node-a"]
        created = perform(
            client,
            components,
            "reservation.create",
            {
                "gpu_uuid": "GPU-bookable-a",
                "start_at": (NOW + timedelta(hours=1)).isoformat(),
                "end_at": (NOW + timedelta(hours=2)).isoformat(),
                "purpose": "Granted member booking",
            },
            "granted-member-create",
        )["outcome"]["result"]["reservation"]
        login(client)
        perform(
            client,
            components,
            "identity.manage_node_reservations",
            parameters([]),
            "admin-revoke-node",
        )
        _, member_session = login(client, MEMBER_TOKEN)
        assert (
            member_session["reservation_booking"]["create_nodes"]
            == member_session["reservation_booking"]["extend_nodes"]
            == []
        )
        assert (
            member_session["reservation_history_available"]
            and "cancel" in member_session["reservation_actions"]
        )
        pending = post(
            client,
            "/internal/commands",
            {
                "command": "reservation.extend",
                "parameters": {
                    "reservation_id": created["id"],
                    "expected_version": 1,
                    "new_end_at": (NOW + timedelta(hours=3)).isoformat(),
                    "reason": "Must be denied after node revocation",
                },
            },
            "denied-extension",
        )
        assert pending.status_code == 202, pending.text
        outcome = pending.json()["outcome"]
        assert (
            post(
                client,
                "/internal/commands/" + outcome["command_id"] + "/confirm",
                {"proof": outcome["proof"]},
                "confirm-denied-extension",
            ).status_code
            == 202
        )
        assert components.worker.run_once().state == "failed"
        failure = client.get("/internal/commands/" + outcome["command_id"] + "/review").json()[
            "outcome"
        ]
        assert failure["code"] == "PERMISSION_DENIED"
        cancelled = perform(
            client,
            components,
            "reservation.cancel",
            {
                "reservation_id": created["id"],
                "expected_version": 1,
                "reason": "Cancel own original booking after access revocation",
            },
            "member-cancel-old",
        )["outcome"]["result"]
        assert cancelled["status"] == "cancelled" and cancelled["version"] == 2


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_public_node_access_uses_existing_cookie_and_general_route(public_portal):
    app, components = public_portal
    with TestClient(app, base_url=PUBLIC_ORIGIN) as client:
        public_login(client)
        actor = client.get("/account/session").json()["actor"]["user_id"]
        value = public_post(
            client,
            "/account/general",
            {"user_ids": [actor]},
            accept=NODE_ACCESS_MEDIA_TYPE,
        )
        assert value.status_code == 200 and value.json()["node_ids"] == ["node-a", "node-b"]
        assert (
            client.post(
                "/account/general",
                json={"user_ids": [actor]},
                headers={"Origin": PUBLIC_ORIGIN, "Accept": NODE_ACCESS_MEDIA_TYPE},
            ).status_code
            == 403
        )
        assert "window.ARISNodeReservationAccess" in client.get("/assets/members.js").text
