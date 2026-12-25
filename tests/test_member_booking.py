from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from aris.apps.composition.m2 import build_m2_components
from aris.apps.composition.reservation_booking import (
    PortalBookingConfig,
    validate_booking_authority,
)
from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.commands.models import CommandIntakeReceipt
from aris.core.contracts import DomainError
from aris.interfaces.slack.config import SlackSettings
from aris.modules.nova.availability_schemas import BasicReservationRules
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.vega.models import GpuDevice, Node
from tests.test_m2_composition import config as m2_config
from tests.test_m2_composition import private_file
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
from tests.test_member_reservation_changes import confirm, seed

BOOKING = {
    "own_reservation_changes": True,
    "booking": {
        "rules": {
            "max_duration_seconds": 86400,
            "min_notice_seconds": 60,
            "max_advance_seconds": 604800,
        },
        "maintenance": [
            {
                "gpu_uuid": "GPU-bookable-" + node,
                "coverage": {
                    "start_at": NOW - timedelta(days=1),
                    "end_at": NOW + timedelta(days=7),
                },
                "windows": [],
            }
            for node in ("a", "b")
        ],
    },
}


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_portal_hints_follow_current_rules_and_failed_rules_do_not_block_account_access(
    portal, monkeypatch
):
    app, components, manager, admin = portal
    rules = BasicReservationRules(
        max_duration_seconds=1200,
        min_notice_seconds=120,
        max_advance_seconds=172800,
        max_concurrent_gpus=1,
    )
    reader = components.portal.booking_rules_reader
    monkeypatch.setattr(
        reader, "rules_reader", SimpleNamespace(rules_in_transaction=lambda db, **kwargs: rules)
    )
    with TestClient(app) as client:
        _, session = login(client)
        assert session["reservation_booking"]["max_duration_seconds"] == 1200
        assert session["reservation_booking"]["max_concurrent_gpus"] == 1
        assert not session["reservation_booking_unavailable"]

        def unavailable(db, **kwargs):
            raise DomainError("QUOTA_NOT_READY", "Configured source differs", 503)

        reader.rules_reader = SimpleNamespace(rules_in_transaction=unavailable)
        response = client.get("/internal/members/session")
        assert response.status_code == 200 and response.json()["actor"]["role"] == "admin"
        assert (
            response.json()["reservation_booking"] is None
            and response.json()["reservation_booking_unavailable"]
        )


def prepare(manager, user, admin):
    _, binding = seed(manager, user, admin)
    with manager.sessions.begin() as db:
        owner_role = db.get(RoleBinding, binding).role_id
        node_role = str(uuid4())
        db.add(Role(id=node_role, name="fixture-booking-nodes"))
        db.flush()
        for name, role in (
            ("reservation.create", node_role),
            ("reservation.extend", node_role),
            ("reservation.extend_own", owner_role),
        ):
            permission = Permission(id=str(uuid4()), name=name)
            db.add(permission)
            db.flush()
            db.add(RolePermission(role_id=role, permission_id=permission.id))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(user),
                role_id=node_role,
                scope_type="node",
                scope_id="node-a",
            )
        )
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


def read(client, intent, **fields):
    response = post(
        client, WORKSPACE_READ_PATH, {"intent": intent, **fields}, accept=WORKSPACE_MEDIA_TYPE
    )
    assert response.status_code == 200, response.text
    return response.json()["facts"]


def command(client, components, name, parameters, key, *, worker=None):
    response = post(client, "/internal/commands", {"command": name, "parameters": parameters}, key)
    assert response.status_code == 202, response.text
    outcome = response.json()["outcome"]
    assert outcome["state"] == "awaiting_confirmation"
    review = client.get("/internal/commands/" + outcome["command_id"] + "/review").json()
    assert review["request"]["scope"] == (
        {"type": "node", "id": "node-a"}
        if name == "reservation.create"
        else {"type": "global", "id": "*"}
    )
    confirm(client, outcome, key + "-confirm")
    result = (worker or components.worker).run_once()
    assert result.state == "succeeded", result
    return client.get("/internal/commands/" + outcome["command_id"] + "/review").json()["outcome"][
        "result"
    ]


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
@pytest.mark.parametrize("purpose", ["Portal booking test", ""])
def test_portal_booking_uses_existing_scope_confirmation_creation_and_extension(
    portal, settings, purpose
):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    prepare(manager, user, admin)
    # Both adapters use the same Nova rules/maintenance, so either existing
    # registered worker may execute a previously confirmed command.
    mirror = build_m2_components(
        manager.sessions,
        settings,
        SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token=""),
        m2_config(
            namespace=manager.administration.namespace,
            commands=("reservation.create", "reservation.extend"),
            **BOOKING["booking"],
        ),
        clock=lambda: NOW,
    )
    with TestClient(app) as client:
        _, session = login(client, MEMBER_TOKEN)
        assert session["reservation_booking"]["create_nodes"] == ["node-a"]
        assert session["reservation_booking"]["extend_nodes"] == ["node-a"]
        choices = read(client, "reservation_choices")
        assert [row["gpu_uuid"] for row in choices["labels"]] == ["GPU-bookable-a"]
        start, end = NOW + timedelta(hours=1), NOW + timedelta(hours=2)
        params = {
            "gpu_uuid": "GPU-bookable-a",
            "start_at": start.isoformat(),
            "end_at": end.isoformat(),
            "purpose": purpose,
        }
        available = read(
            client,
            "reservation_availability",
            **{key: params[key] for key in ("gpu_uuid", "start_at", "end_at")},
        )
        assert available["code"] == "AVAILABLE" and available["available"] is True
        with manager.sessions() as db:
            assert db.scalar(select(func.count()).select_from(CommandIntakeReceipt)) == 0
        created = command(client, components, "reservation.create", params, "portal-create")[
            "reservation"
        ]
        assert created["version"] == 1 and created["purpose"] == params["purpose"]
        changed = command(
            client,
            components,
            "reservation.extend",
            {
                "reservation_id": created["id"],
                "expected_version": 1,
                "new_end_at": (end + timedelta(minutes=30)).isoformat(),
                "reason": "Portal extension test",
            },
            "portal-extend",
            worker=mirror.commands,
        )["reservation"]
        assert changed["version"] == 2
        moved = command(
            client,
            components,
            "reservation.reschedule",
            {
                "reservation_id": created["id"],
                "expected_version": 2,
                "new_start_at": (start + timedelta(minutes=10)).isoformat(),
                "new_end_at": end.isoformat(),
                "reason": "Move both times",
            },
            "portal-reschedule",
        )["reservation"]
        assert moved["id"] == created["id"] and moved["version"] == 3
        assert moved["purpose"] == purpose
        with manager.sessions() as db:
            row = db.get(Reservation, created["id"])
            assert row.owner_id == str(user) and row.status == "confirmed"
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(ReservationEvent)
                    .where(ReservationEvent.reservation_id == row.id)
                )
                == 3
            )


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_booking_does_not_open_other_nodes_or_assume_unknown_maintenance_is_free(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    prepare(manager, user, admin)
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)
        start, end = NOW + timedelta(hours=1), NOW + timedelta(hours=2)
        foreign = post(
            client,
            WORKSPACE_READ_PATH,
            {
                "intent": "reservation_availability",
                "gpu_uuid": "GPU-bookable-b",
                "start_at": start.isoformat(),
                "end_at": end.isoformat(),
            },
            accept=WORKSPACE_MEDIA_TYPE,
        )
        assert foreign.status_code == 403
        unknown = read(
            client,
            "reservation_availability",
            gpu_uuid="GPU-bookable-a",
            start_at=(NOW + timedelta(days=7) - timedelta(hours=1)).isoformat(),
            end_at=(NOW + timedelta(days=7) + timedelta(hours=1)).isoformat(),
        )
        assert unknown["code"] == "NOT_EVALUATED" and unknown["available"] is None
        denied = post(
            client,
            "/internal/commands",
            {
                "command": "reservation.create",
                "parameters": {
                    "gpu_uuid": "GPU-bookable-b",
                    "start_at": start.isoformat(),
                    "end_at": end.isoformat(),
                    "purpose": "Not authorized",
                },
            },
            "foreign-node-create",
        )
        assert denied.status_code == 403
        with manager.sessions() as db:
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(Reservation)
                    .where(Reservation.gpu_uuid.like("GPU-bookable-%"))
                )
                == 0
            )


def test_live_booking_requires_matching_shared_authority_before_construction(tmp_path):
    shared = m2_config(commands=("reservation.create", "reservation.extend"), **BOOKING["booking"])
    booking = PortalBookingConfig.model_validate(BOOKING["booking"])
    with pytest.raises(ValueError, match="shared Nova runtime reference"):
        validate_booking_authority(booking, shared.namespace, require_reference=True)
    path = private_file(tmp_path, shared)
    bound = booking.model_copy(update={"authority_ref": path})
    validate_booking_authority(bound, shared.namespace, require_reference=True)
    changed = bound.model_copy(
        update={"rules": bound.rules.model_copy(update={"max_duration_seconds": 3600})}
    )
    with pytest.raises(ValueError, match="runtime differ"):
        validate_booking_authority(changed, shared.namespace, require_reference=True)
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private regular"):
        validate_booking_authority(bound, shared.namespace, require_reference=True)
