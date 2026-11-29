"""Shared dynamic calendars, atomic confirmation, authority and reservation races."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.apps.composition.m2 import build_m2_components
from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
)
from aris.core.access.administration import AccessAdministrationService
from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.schemas import (
    ActorContext,
    CommandContext,
    CommandExecution,
    CommandRequest,
    ConfirmCommand,
)
from aris.core.contracts import DomainError
from aris.interfaces.members.maintenance import MAINTENANCE_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.modules.nova.availability_schemas import AvailabilityQuery, AvailabilityWindow
from aris.modules.nova.maintenance_models import MaintenanceCalendarRow
from aris.modules.nova.maintenance_schemas import MAINTENANCE_PERMISSION, PublishMaintenanceCalendar
from aris.modules.nova.models import Reservation, ReservationEvent
from tests.test_m2_composition import config as m2_config
from tests.test_member_booking import BOOKING, prepare
from tests.test_member_portal_api import MEMBER_TOKEN, NOW, issue, login, post, register
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import GLOBAL
from tests.test_member_portal_core import members as members

ENABLED = {
    **BOOKING,
    "booking": {**BOOKING["booking"], "maintenance_calendar": True},
    "maintenance_administration": True,
    "worker_limits": {
        "lock_timeout_ms": 1000,
        "statement_timeout_ms": 3000,
        "transaction_timeout_ms": 15000,
        "lease_seconds": 30,
        "max_attempts": 3,
        "retry_base_seconds": 1,
    },
}
NODE = AccessScope(type="node", id="node-a")


@pytest.fixture
def maintenance(portal, settings):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    prepare(manager, user, admin)
    administration = AccessAdministrationService(
        manager.sessions,
        manager.administration.namespace,
        scopes=manager.administration.scopes,
        permission_catalog=(MAINTENANCE_PERMISSION,),
        clock=lambda: NOW,
    )
    administration.apply(
        AdministrationContext(
            actor_id=admin,
            request_id="calendar-test-grant",
            reason="Grant fixture calendar management",
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="fixture_calendar_admin", permissions=(MAINTENANCE_PERMISSION,)),
                BindRole(
                    user_id=admin, role_name="fixture_calendar_admin", scope=GLOBAL, present=True
                ),
            )
        ),
    )
    mirror = build_m2_components(
        manager.sessions,
        settings,
        SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token=""),
        m2_config(
            namespace=manager.administration.namespace,
            commands=("reservation.create", "reservation.extend"),
            **ENABLED["booking"],
        ),
        clock=lambda: NOW,
    )
    return SimpleNamespace(
        app=app,
        components=components,
        manager=manager,
        admin=admin,
        user=user,
        service=components.portal.maintenance.service,
        commands=components.worker.commands,
        administration=administration,
        mirror=mirror,
    )


def view(p):
    with p.manager.sessions() as db:
        return p.service.view_in_transaction(
            db, ActorContext(actor_id=p.admin, request_id="calendar-read"), "node-a"
        )


def payload(p, *, windows=(), end=None):
    current = view(p)
    return PublishMaintenanceCalendar(
        node_id="node-a",
        targets=tuple({"gpu_uuid": d.gpu_uuid, "expected": d.reference} for d in current.devices),
        coverage=AvailabilityWindow(
            start_at=NOW - timedelta(days=1), end_at=end or NOW + timedelta(days=6)
        ),
        windows=windows,
        confirmed_review=True,
    )


def pending(p, name, value, *, actor=None):
    return p.commands.execute(
        CommandContext(
            actor_id=actor or p.admin,
            request_id="calendar-test-submit",
            idempotency_key=str(uuid4()),
        ),
        CommandRequest(command=name, scope=NODE, parameters=value),
    )


def confirm(p, value, *, actor=None):
    return p.commands.confirm(
        ActorContext(actor_id=actor or p.admin, request_id="calendar-test-confirm"),
        ConfirmCommand(command_id=value.command_id, proof=value.proof),
    )


def publish(p, request):
    return confirm(p, pending(p, "maintenance.publish_calendar", request.model_dump(mode="json")))


def booking(p, *, start=1, end=2):
    return pending(
        p,
        "reservation.create",
        {
            "gpu_uuid": "GPU-bookable-a",
            "start_at": (NOW + timedelta(hours=start)).isoformat(),
            "end_at": (NOW + timedelta(hours=end)).isoformat(),
            "purpose": "Calendar fixture",
        },
        actor=p.user,
    )


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_calendar_cookie_confirmation_is_shared_and_preserves_existing_booking(maintenance):
    p = maintenance
    created = confirm(p, booking(p), actor=p.user).result["reservation"]
    request = payload(
        p,
        windows=(
            AvailabilityWindow(start_at=NOW + timedelta(hours=1), end_at=NOW + timedelta(hours=4)),
        ),
    )
    before = view(p)
    with TestClient(p.app) as client:
        _, current = login(client)
        assert current["maintenance_calendar_available"]
        read = post(
            client,
            "/internal/members/general",
            {"node_id": "node-a"},
            accept=MAINTENANCE_MEDIA_TYPE,
        )
        assert read.status_code == 200 and read.json() == before.model_dump(mode="json")
        assert (
            post(
                client,
                "/internal/members/general",
                {"node_id": "other"},
                accept=MAINTENANCE_MEDIA_TYPE,
            ).status_code
            == 403
        )
        _, current = login(client, MEMBER_TOKEN)
        assert not current["maintenance_calendar_available"]
        assert (
            post(
                client,
                "/internal/members/general",
                {"node_id": "node-a"},
                accept=MAINTENANCE_MEDIA_TYPE,
            ).status_code
            == 403
        )
        assert (
            post(
                client,
                "/internal/commands",
                {
                    "command": "maintenance.publish_calendar",
                    "parameters": request.model_dump(mode="json"),
                },
                "member-calendar-denied",
            ).status_code
            == 403
        )
    waiting = pending(p, "maintenance.publish_calendar", request.model_dump(mode="json"))
    assert view(p) == before
    saved = confirm(p, waiting)
    assert saved.state == "succeeded" and saved.result["affected_reservations"] == 1
    assert confirm(p, waiting).result == saved.result
    current = view(p)
    assert all(d.reference.revision == 1 and d.source == "saved" for d in current.devices)
    assert len(current.history) == 1
    with p.manager.sessions() as db:
        original = db.get(Reservation, created["id"])
        assert original.status == "confirmed"
        assert (
            db.scalar(
                select(func.count())
                .select_from(ReservationEvent)
                .where(ReservationEvent.reservation_id == created["id"])
            )
            == 1
        )
        query = AvailabilityQuery(
            gpu_uuid="GPU-bookable-a",
            start_at=NOW + timedelta(hours=2),
            end_at=NOW + timedelta(hours=3),
        )
        shared = p.mirror.commands.commands.commands["reservation.create"][
            1
        ].reservations.availability
        assert shared.assess_in_transaction(db, query).reason == "MAINTENANCE_OVERLAP"
    with pytest.raises(DomainError) as rejected:
        confirm(p, booking(p, start=2, end=3), actor=p.user)
    assert rejected.value.message == "MAINTENANCE_OVERLAP"
    extension = p.commands.execute(
        CommandContext(actor_id=p.user, request_id="calendar-extend", idempotency_key=str(uuid4())),
        CommandRequest(
            command="reservation.extend",
            scope=GLOBAL,
            parameters={
                "reservation_id": created["id"],
                "expected_version": 1,
                "new_end_at": (NOW + timedelta(hours=3)).isoformat(),
                "reason": "Fixture extension",
            },
        ),
    )
    with pytest.raises(DomainError) as extension_denied:
        confirm(p, extension, actor=p.user)
    assert extension_denied.value.message == "MAINTENANCE_OVERLAP"


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_calendar_range_never_falls_back_and_stale_or_revoked_confirmation_cannot_save(maintenance):
    p = maintenance
    old = payload(p)
    publish(p, payload(p, end=NOW + timedelta(days=1)))
    with p.manager.sessions() as db:
        availability = p.mirror.commands.commands.commands["reservation.create"][
            1
        ].reservations.availability
        decision = availability.assess_in_transaction(
            db,
            AvailabilityQuery(
                gpu_uuid="GPU-bookable-a",
                start_at=NOW + timedelta(days=2),
                end_at=NOW + timedelta(days=2, hours=1),
            ),
        )
        assert decision.code == "NOT_EVALUATED" and decision.reason == "MAINTENANCE_NOT_COVERED"
    with pytest.raises(DomainError) as stale:
        publish(p, old)
    assert stale.value.code == "CONFLICT"
    waiting = pending(p, "maintenance.publish_calendar", payload(p).model_dump(mode="json"))
    p.administration.apply(
        AdministrationContext(
            actor_id=p.admin, request_id="revoke-calendar-admin", reason="Revoke fixture access"
        ),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=p.admin, role_name="fixture_calendar_admin", scope=GLOBAL, present=False
                ),
            )
        ),
    )
    with pytest.raises(DomainError) as denied:
        confirm(p, waiting)
    assert denied.value.code == "PERMISSION_DENIED"
    with p.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(MaintenanceCalendarRow)) == 1


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
def test_calendar_batch_rollback_and_immutable_history(maintenance, monkeypatch):
    p = maintenance
    # Two present GPUs on the same node exercise an actual multi-row calendar save.
    from aris.modules.vega.models import GpuDevice

    with p.manager.sessions.begin() as db:
        db.add(
            GpuDevice(
                gpu_uuid="GPU-extra-a",
                node_id="node-a",
                index=1,
                model="Second A6000",
                memory_total_mib=49152,
                memory_used_mib=0,
                utilization_percent=0,
                temperature_c=35,
                present=True,
            )
        )
    before = view(p)
    request = payload(p)
    from aris.modules.nova.maintenance_repo import MaintenanceCalendarRepository

    original = MaintenanceCalendarRepository.insert
    with monkeypatch.context() as patch:
        calls = []

        def interrupted(repo, value):
            calls.append(value)
            if len(calls) == 2:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "fixture second insert", 503)
            original(repo, value)

        patch.setattr(MaintenanceCalendarRepository, "insert", interrupted)
        with pytest.raises(DomainError):
            publish(p, request)
    assert len(calls) == 2 and view(p) == before
    publish(p, payload(p))
    for statement in (
        "UPDATE reservation_maintenance_calendars SET revision=99",
        "DELETE FROM reservation_maintenance_calendars",
    ):
        with pytest.raises(DBAPIError), p.manager.sessions.begin() as db:
            db.execute(text(statement))
    if p.manager.sessions.kw["bind"].dialect.name == "postgresql":
        with pytest.raises(DBAPIError), p.manager.sessions.begin() as db:
            db.execute(text("TRUNCATE reservation_maintenance_calendars"))
    monkeypatch.setenv(
        "ARIS_DATABASE_URL", p.manager.sessions.kw["bind"].url.render_as_string(hide_password=False)
    )
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    with pytest.raises(RuntimeError, match="maintenance history prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0065")
    assert all(d.reference.revision == 1 for d in view(p).devices)


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"),
    reason="PostgreSQL maintenance/reservation transaction locks",
)
def test_calendar_first_version_and_booking_publication_races(maintenance):
    p = maintenance
    request = payload(
        p,
        windows=(
            AvailabilityWindow(start_at=NOW + timedelta(hours=1), end_at=NOW + timedelta(hours=4)),
        ),
    )
    one = pending(p, "maintenance.publish_calendar", request.model_dump(mode="json"))
    two = pending(p, "maintenance.publish_calendar", request.model_dump(mode="json"))
    barrier = Barrier(2)

    def run(value):
        barrier.wait(timeout=5)
        try:
            return confirm(p, value).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, (one, two))) == ["CONFLICT", "succeeded"]
    # Re-open the window, then race the next publication against a booking.
    publish(p, payload(p))
    calendar = pending(
        p,
        "maintenance.publish_calendar",
        payload(p, windows=request.windows).model_dump(mode="json"),
    )
    reserve = booking(p)
    barrier = Barrier(2)

    def attempt(item):
        value, actor = item
        barrier.wait(timeout=5)
        try:
            return confirm(p, value, actor=actor)
        except DomainError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        saved, booked = tuple(pool.map(attempt, ((calendar, p.admin), (reserve, p.user))))
    assert saved.state == "succeeded"
    if isinstance(booked, DomainError):
        assert (
            booked.message == "MAINTENANCE_OVERLAP" and saved.result["affected_reservations"] == 0
        )
    else:
        assert booked.state == "succeeded" and saved.result["affected_reservations"] == 1


@pytest.mark.parametrize("portal", [ENABLED], indirect=True)
@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"), reason="PostgreSQL old-snapshot exclusion"
)
def test_calendar_writes_reject_an_old_repeatable_read_snapshot(maintenance):
    p = maintenance
    request = payload(p)
    waiting = pending(p, "maintenance.publish_calendar", request.model_dump(mode="json"))
    engine = p.manager.sessions.kw["bind"]
    with (
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection,
        Session(bind=connection) as db,
    ):
        assert db.scalar(select(func.count()).select_from(MaintenanceCalendarRow)) == 0
        publish(p, request)
        principal = p.manager.access.require_permission(
            AccessRequest(user_id=p.admin, permission="identity.manage", scope=GLOBAL)
        )
        with pytest.raises(DomainError) as rejected:
            p.service.publish_in_transaction(
                db,
                CommandExecution(
                    actor_id=p.admin,
                    request_id="old-calendar-snapshot",
                    command_id=waiting.command_id,
                    scope=NODE,
                ),
                principal,
                request,
            )
        assert rejected.value.code == "NOT_EVALUATED"
    assert view(p).devices[0].reference.revision == 1


def test_maintenance_empty_migration_roundtrip(database_url, monkeypatch):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0065")
    command.upgrade(cfg, "0066")
    command.downgrade(cfg, "0065")
    command.upgrade(cfg, "head")
