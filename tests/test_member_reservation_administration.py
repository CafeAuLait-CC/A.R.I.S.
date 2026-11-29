"""Administrator actions stay bound to workspace, node, owner and history version."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
    UpdateUser,
)
from aris.core.access.administration import AccessAdministrationService
from aris.core.access.models import ExternalIdentity
from aris.core.access.schemas import AccessRequest
from aris.core.commands.schemas import (
    ActorContext,
    CommandContext,
    CommandExecution,
    CommandRequest,
    ConfirmCommand,
)
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.interfaces.members.reservation_admin import ADMIN_RESERVATIONS_MEDIA_TYPE
from aris.modules.nova.administration import ReservationAdministrationService
from aris.modules.nova.availability_schemas import AvailabilityWindow
from aris.modules.nova.maintenance_schemas import MAINTENANCE_PERMISSION
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.reservation_admin_commands import CancelWorkspaceReservationCommand
from aris.modules.nova.reservation_admin_queries import ReservationAdministrationBoundary
from aris.modules.nova.reservation_admin_schemas import (
    ADMIN_RESERVATION_PERMISSIONS,
    AdministrativeReservationQuery,
)
from aris.modules.nova.reservation_schemas import AdministrativeReservationChange
from aris.modules.vega.models import GpuDevice, Node
from tests.test_maintenance_calendar import ENABLED as CALENDARS
from tests.test_maintenance_calendar import payload as calendar_payload
from tests.test_maintenance_calendar import publish as publish_calendar
from tests.test_member_booking import prepare
from tests.test_member_portal_api import MEMBER_TOKEN, NOW, issue, login, perform, post, register
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import GLOBAL
from tests.test_member_portal_core import members as members
from tests.test_public_member_portal import ORIGIN as PUBLIC_ORIGIN
from tests.test_public_member_portal import login as public_login
from tests.test_public_member_portal import post as public_post
from tests.test_public_member_portal import public_portal as public_portal

ENABLED = {**CALENDARS, "reservation_administration": True}


@pytest.fixture
def administrative(portal, members):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    prepare(manager, user, admin)
    service = AccessAdministrationService(
        manager.sessions,
        manager.administration.namespace,
        scopes=manager.administration.scopes,
        permission_catalog=(*ADMIN_RESERVATION_PERMISSIONS, MAINTENANCE_PERMISSION),
        clock=lambda: members[3][0],
    )
    service.apply(
        AdministrationContext(
            actor_id=admin,
            request_id="admin-reservation-fixture-grant",
            reason="Prepare fixture administrative access",
        ),
        AdministrationBatch(
            changes=(
                DefineRole(
                    name="fixture_reservation_admin",
                    permissions=(*ADMIN_RESERVATION_PERMISSIONS, MAINTENANCE_PERMISSION),
                ),
                BindRole(
                    user_id=admin, role_name="fixture_reservation_admin", scope=GLOBAL, present=True
                ),
            )
        ),
    )
    return SimpleNamespace(
        app=app,
        components=components,
        manager=manager,
        admin=admin,
        user=user,
        commands=components.worker.commands,
        queries=components.portal.reservation_administration.queries,
        administration=service,
        clock=members[3],
    )


def pending(p, name, parameters, *, actor=None, scope=GLOBAL):
    return p.commands.execute(
        CommandContext(
            actor_id=actor or p.admin,
            request_id="admin-reservation-submit",
            idempotency_key=str(uuid4()),
        ),
        CommandRequest(command=name, scope=scope, parameters=parameters),
    )


def confirm(p, value, *, actor=None):
    return p.commands.confirm(
        ActorContext(actor_id=actor or p.admin, request_id="admin-reservation-confirm"),
        ConfirmCommand(command_id=value.command_id, proof=value.proof),
    )


def create(p, start=1, end=2):
    from aris.core.access.schemas import AccessScope

    return confirm(
        p,
        pending(
            p,
            "reservation.create",
            {
                "gpu_uuid": "GPU-bookable-a",
                "start_at": (NOW + timedelta(hours=start)).isoformat(),
                "end_at": (NOW + timedelta(hours=end)).isoformat(),
                "purpose": "Member-owned reservation",
            },
            actor=p.user,
            scope=AccessScope(type="node", id="node-a"),
        ),
        actor=p.user,
    ).result["reservation"]


def change(p, row, operation="cancel"):
    return pending(
        p,
        "reservation.admin_" + operation,
        {
            "reservation_id": row["id"],
            "expected_owner_id": str(p.user),
            "boundary_fingerprint": p.queries.boundary.fingerprint,
            "expected_version": row["version"],
            "reason": "Administrator test from member portal.",
        },
    )


def page(p, **parameters):
    with p.manager.sessions() as db:
        return p.queries.page_in_transaction(
            db,
            ActorContext(actor_id=p.admin, request_id="admin-page"),
            AdministrativeReservationQuery(node_id="node-a", **parameters),
        )


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_admin_cookie_cancel_and_release_preserve_the_member_and_original_window(administrative):
    p = administrative
    first = create(p)
    calendar = SimpleNamespace(**{**vars(p), "service": p.components.portal.maintenance.service})
    publish_calendar(
        calendar,
        calendar_payload(
            calendar,
            windows=(
                AvailabilityWindow(
                    start_at=NOW + timedelta(hours=1), end_at=NOW + timedelta(hours=2)
                ),
            ),
        ),
    )
    with TestClient(p.app) as client:
        _, session = login(client)
        assert session["reservation_administration_available"]
        response = post(
            client,
            "/internal/members/general",
            {"node_id": "node-a"},
            accept=ADMIN_RESERVATIONS_MEDIA_TYPE,
        )
        assert response.status_code == 200 and response.json()["items"][0]["owner_id"] == str(
            p.user
        )
        assert response.json()["items"][0]["can_cancel"]
        assert response.json()["items"][0]["maintenance_conflict"] is True
        _, session = login(client, MEMBER_TOKEN)
        assert not session["reservation_administration_available"]
        assert (
            post(
                client,
                "/internal/members/general",
                {"node_id": "node-a"},
                accept=ADMIN_RESERVATIONS_MEDIA_TYPE,
            ).status_code
            == 403
        )
        assert (
            post(
                client,
                "/internal/commands",
                {
                    "command": "reservation.admin_cancel",
                    "parameters": {
                        "reservation_id": first["id"],
                        "expected_owner_id": str(p.user),
                        "boundary_fingerprint": p.queries.boundary.fingerprint,
                        "expected_version": 1,
                        "reason": "Not permitted",
                    },
                },
                "member-denied-admin",
            ).status_code
            == 403
        )
        login(client)
        saved = perform(
            client,
            p.components,
            "reservation.admin_cancel",
            {
                "reservation_id": first["id"],
                "expected_owner_id": str(p.user),
                "boundary_fingerprint": p.queries.boundary.fingerprint,
                "expected_version": 1,
                "reason": "Cancelled by administrator from member portal.",
            },
            "admin-cancel",
        )["outcome"]["result"]
        assert (
            saved["owner_id"] == str(p.user)
            and saved["actor_id"] == str(p.admin)
            and saved["administrative"]
        )
        assert saved["reservation"]["status"] == "cancelled"
        assert not page(p).items
        second = create(p, start=3, end=4)
        p.clock[0] = NOW + timedelta(hours=3, minutes=1)
        with p.manager.sessions.begin() as db:
            db.execute(
                update(GpuDevice)
                .where(GpuDevice.gpu_uuid == "GPU-bookable-a")
                .values(present=False)
            )
        p.manager.administration.apply(
            AdministrationContext(
                actor_id=p.admin,
                request_id="suspend-booking-owner",
                reason="Fixture suspended member",
            ),
            AdministrationBatch(
                changes=(
                    UpdateUser(
                        user_id=p.user,
                        profile={"display_name": "Suspended owner", "timezone": "UTC"},
                        status="suspended",
                    ),
                )
            ),
        )
        current = page(p)
        assert len(current.items) == 1 and current.items[0].can_release
        assert current.items[0].owner_name == "Suspended owner"
        released = perform(
            client,
            p.components,
            "reservation.admin_release",
            {
                "reservation_id": second["id"],
                "expected_owner_id": str(p.user),
                "boundary_fingerprint": p.queries.boundary.fingerprint,
                "expected_version": 1,
                "reason": "Released by administrator from member portal.",
            },
            "admin-release",
        )["outcome"]["result"]
        assert released["owner_id"] == str(p.user) and released["actor_id"] == str(p.admin)
        assert released["reservation"]["status"] == "completed"
        with p.manager.sessions() as db:
            row = db.get(Reservation, second["id"])
            assert row.owner_id == str(p.user) and utc(row.end_at) == NOW + timedelta(hours=4)
            event = db.scalar(
                select(ReservationEvent).where(
                    ReservationEvent.reservation_id == row.id, ReservationEvent.version == 2
                )
            )
            assert event.payload["owner_id"] == str(p.user) and event.payload["administrative"]
            assert event.actor == str(p.admin)


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
@pytest.mark.parametrize("outside", ["workspace", "node"])
def test_admin_page_and_change_cannot_cross_workspace_or_configured_nodes(administrative, outside):
    p = administrative
    created = create(p)
    waiting = change(p, created)
    with p.manager.sessions.begin() as db:
        if outside == "workspace":
            db.execute(
                update(ExternalIdentity)
                .where(ExternalIdentity.user_id == str(p.user))
                .values(namespace="TOTHER")
            )
        else:
            db.add(
                Node(
                    id="node-other",
                    agent_id="agent-other",
                    hostname="outside.local",
                    agent_version="fixture",
                    last_seq=0,
                    observed_at=NOW,
                    received_at=NOW,
                )
            )
            db.flush()
            db.execute(
                update(GpuDevice)
                .where(GpuDevice.gpu_uuid == "GPU-bookable-a")
                .values(node_id="node-other")
            )
    assert not page(p).items
    with pytest.raises(DomainError) as denied:
        confirm(p, waiting)
    assert denied.value.code == "PERMISSION_DENIED"
    with p.manager.sessions() as db:
        assert db.get(Reservation, created["id"]).status == "confirmed"


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_old_admin_confirmation_cannot_override_a_member_extension_or_revocation(administrative):
    p = administrative
    created = create(p)
    old = change(p, created)
    extended = confirm(
        p,
        pending(
            p,
            "reservation.extend",
            {
                "reservation_id": created["id"],
                "expected_version": 1,
                "new_end_at": (NOW + timedelta(hours=3)).isoformat(),
                "reason": "Member extended own reservation",
            },
            actor=p.user,
        ),
        actor=p.user,
    )
    assert extended.state == "succeeded"
    with pytest.raises(DomainError) as stale:
        confirm(p, old)
    assert stale.value.code == "CONFLICT" and page(p).items[0].reservation.version == 2
    new = change(p, {**created, "version": 2})
    p.administration.apply(
        AdministrationContext(
            actor_id=p.admin,
            request_id="revoke-admin-reservations",
            reason="Revoke fixture permission",
        ),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=p.admin,
                    role_name="fixture_reservation_admin",
                    scope=GLOBAL,
                    present=False,
                ),
            )
        ),
    )
    with pytest.raises(DomainError) as denied:
        confirm(p, new)
    assert denied.value.code == "PERMISSION_DENIED"
    with pytest.raises(DomainError) as read:
        page(p)
    assert read.value.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_admin_reservation_paging_and_upcoming_filter(administrative):
    p = administrative
    expected = {create(p, start=i, end=i + 1)["id"] for i in (1, 3, 5)}
    found = set()
    cursor = None
    while True:
        current = page(p, limit=1, cursor=cursor)
        assert len(current.items) == 1
        id = str(current.items[0].reservation.id)
        assert id not in found
        found.add(id)
        cursor = current.next_cursor
        if cursor is None:
            break
    assert found == expected
    p.clock[0] = NOW + timedelta(days=1)
    assert not page(p).items and len(page(p, upcoming_only=False).items) == 3


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_public_admin_reservations_keep_cookie_csrf_and_member_boundaries(
    administrative, public_portal
):
    p = administrative
    created = create(p)
    app, _ = public_portal
    with TestClient(app, base_url=PUBLIC_ORIGIN) as client:
        public_login(client)
        result = public_post(
            client, "/account/general", {"node_id": "node-a"}, accept=ADMIN_RESERVATIONS_MEDIA_TYPE
        )
        assert (
            result.status_code == 200
            and result.json()["items"][0]["reservation"]["id"] == created["id"]
        )
        assert (
            client.post(
                "/account/general",
                json={"node_id": "node-a"},
                headers={"Origin": PUBLIC_ORIGIN, "Accept": ADMIN_RESERVATIONS_MEDIA_TYPE},
            ).status_code
            == 403
        )

        assert (
            client.post(
                "/account/login",
                json={"credential": MEMBER_TOKEN},
                headers={"Origin": PUBLIC_ORIGIN},
            ).status_code
            == 200
        )
        assert (
            public_post(
                client,
                "/account/general",
                {"node_id": "node-a"},
                accept=ADMIN_RESERVATIONS_MEDIA_TYPE,
            ).status_code
            == 403
        )


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_scope_bound_admin_request_cannot_run_on_a_wider_or_unscoped_executor(administrative):
    p = administrative
    created = create(p)
    waiting = change(p, created)
    request = AdministrativeReservationChange(
        reservation_id=created["id"],
        expected_owner_id=p.user,
        expected_version=1,
        reason="Scoped fixture",
        boundary_fingerprint=p.queries.boundary.fingerprint,
    )
    unscoped = ReservationAdministrationService(p.manager.sessions, clock=lambda: p.clock[0])
    with pytest.raises(ValueError):
        CancelWorkspaceReservationCommand(unscoped)
    broader = ReservationAdministrationService(
        p.manager.sessions,
        clock=lambda: p.clock[0],
        boundary=ReservationAdministrationBoundary(
            p.manager.sessions,
            p.queries.boundary.namespace,
            p.queries.boundary.targets,
            ("node-a", "node-b", "node-other"),
        ),
    )
    with pytest.raises(ValueError):
        CancelWorkspaceReservationCommand(broader).normalize(request.model_dump(mode="json"))
    principal = p.manager.access.require_permission(
        AccessRequest(user_id=p.admin, permission="reservation.cancel_any", scope=GLOBAL)
    )
    for target, code in ((unscoped, "PERMISSION_DENIED"), (broader, "CONFLICT")):
        with p.manager.sessions.begin() as db, pytest.raises(DomainError) as denied:
            target.cancel_in_transaction(
                db,
                CommandExecution(
                    actor_id=p.admin,
                    request_id="different-admin-scope",
                    command_id=waiting.command_id,
                    scope=GLOBAL,
                ),
                principal,
                request,
            )
        assert denied.value.code == code
    assert page(p).items[0].reservation.status == "confirmed"


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"),
    reason="PostgreSQL scoped administrator contention",
)
def test_scoped_admin_competing_confirmations_append_only_one_change(administrative):
    p = administrative
    created = create(p)
    waiting = (change(p, created), change(p, created))
    barrier = Barrier(2)

    def run(value):
        barrier.wait(timeout=5)
        try:
            return confirm(p, value).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, waiting)) == ["CONFLICT", "succeeded"]
    row = page(p, upcoming_only=False).items[0].reservation
    assert row.status == "cancelled" and row.version == 2
