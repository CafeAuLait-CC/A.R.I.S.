"""The portal calendar shares only bookable GPU time, with local week boundaries."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from aris.core.access.models import Permission, Role, RolePermission
from aris.interfaces.members.api import HARDWARE_MEDIA_TYPE, RESERVATION_WEEK_MEDIA_TYPE
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.vega.models import GpuDevice
from tests.test_member_booking import BOOKING, prepare
from tests.test_member_portal_api import MEMBER_TOKEN, NOW, issue, login, post, register
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import members as members

PATH = "/internal/members/general"


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_calendar_masks_other_members_and_excludes_cancelled_or_outside_records(portal):
    app, _, manager, admin = portal
    member = register(manager, admin)
    issue(manager, admin, member)
    prepare(manager, member, admin)
    monday = date(2026, 11, 2)
    noon = datetime(2026, 11, 2, 12, tzinfo=UTC)
    ids = {}
    with manager.sessions.begin() as db:
        for uuid, node, index, present in (
            ("GPU-empty-a", "node-a", 7, True),
            ("GPU-absent-a", "node-a", 3, False),
            ("GPU-replaced-a", "node-a", 0, False),
            ("GPU-removed-a", "node-a", 12, False),
            ("GPU-empty-b", "node-b", 9, True),
        ):
            db.add(
                GpuDevice(
                    gpu_uuid=uuid,
                    node_id=node,
                    index=index,
                    present=present,
                    model="Fixture",
                    memory_total_mib=2048,
                    memory_used_mib=0,
                    utilization_percent=0,
                )
            )
        active_bookings = [
            (-48, member, "completed"),
            (0, member, "confirmed"),
            (4, admin, "confirmed"),
            (8, admin, "cancelled"),
            (200, admin, "confirmed"),
        ]
        for uuid, bookings in (
            ("GPU-bookable-a", active_bookings),
            ("GPU-bookable-b", active_bookings),
            ("GPU-absent-a", [(5, member, "completed")]),
            ("GPU-replaced-a", [(6, admin, "completed")]),
        ):
            for offset, owner, status in bookings:
                rid = str(uuid4())
                ids[uuid, offset] = rid
                db.add(
                    Reservation(
                        id=rid,
                        owner_id=str(owner),
                        gpu_uuid=uuid,
                        start_at=noon + timedelta(hours=offset),
                        end_at=noon + timedelta(hours=offset + 1),
                        status=status,
                        purpose="Private research topic",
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
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)

        def calendar(node, day=monday):
            return post(
                client,
                PATH,
                {"monday": day.isoformat(), "node_id": node},
                accept=RESERVATION_WEEK_MEDIA_TYPE,
            )

        node = calendar("node-a")
        assert node.status_code == 200, node.text
        report = node.json()
        assert report["gpu_indices"] == [0, 3, 7]
        assert len(report["day_boundaries"]) == 8 and report["includes_other_bookings"]
        assert [(row["gpu_index"], row["mine"]) for row in report["bookings"]] == [
            (0, True),
            (0, False),
            (3, True),
            (0, False),
        ]
        assert all(
            set(row) == {"mine", "start_at", "end_at", "gpu_index"} for row in report["bookings"]
        )
        assert "Private research topic" not in node.text and str(admin) not in node.text
        interactive = post(
            client,
            PATH,
            {"monday": monday.isoformat(), "node_id": "node-a", "include_my_actions": True},
            accept=RESERVATION_WEEK_MEDIA_TYPE,
        )
        own_row, *others = interactive.json()["bookings"]
        assert own_row.pop("action") == {
            "id": ids["GPU-bookable-a", 0],
            "status": "confirmed",
            "version": 1,
        }
        assert [own_row, *others] == report["bookings"]
        assert ids["GPU-bookable-a", 4] not in interactive.text
        assert "Private research topic" not in interactive.text
        own = calendar("node-b").json()
        assert own["gpu_indices"] == [0, 9]
        assert not own["includes_other_bookings"] and [row["mine"] for row in own["bookings"]] == [
            True
        ]
        assert calendar("unconfigured").status_code == 403
        quiet = calendar("node-a", monday + timedelta(days=21)).json()
        assert quiet["gpu_indices"] == [0, 7] and quiet["bookings"] == []
        assert calendar("node-a", monday + timedelta(days=1)).status_code == 422
        with manager.sessions.begin() as db:
            db.execute(
                delete(RolePermission).where(
                    RolePermission.role_id
                    == select(Role.id).where(Role.name == "member").scalar_subquery(),
                    RolePermission.permission_id
                    == select(Permission.id)
                    .where(Permission.name == "usage.read_general")
                    .scalar_subquery(),
                )
            )
        private = calendar("node-a").json()
        assert not private["includes_other_bookings"] and private["gpu_indices"] == [0, 3]
        assert all(row["mine"] for row in private["bookings"])
        assert calendar("node-b", monday + timedelta(days=21)).json()["gpu_indices"] == []


def test_overview_hardware_is_independent_of_usage_and_workspace(portal, monkeypatch):
    app, components, _, _ = portal

    def unexpected(*args, **kwargs):
        pytest.fail("The hardware page attempted a usage query")

    monkeypatch.setattr(components.portal.general_usage, "total", unexpected)
    with TestClient(app) as client:
        login(client)
        node = post(client, PATH, {"node_id": "node-a"}, accept=HARDWARE_MEDIA_TYPE)
        assert node.status_code == 200, node.text
        assert node.json()["node_id"] == "node-a" and "recorded_usage" not in node.json()
        assert (
            post(client, PATH, {"node_id": "outside"}, accept=HARDWARE_MEDIA_TYPE).status_code
            == 403
        )
