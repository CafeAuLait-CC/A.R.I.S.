"""A future reservation changes in place or remains completely unchanged."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import delete, event

from aris.core.access.models import RolePermission
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.availability_schemas import AvailabilityWindow
from aris.modules.nova.commands import (
    CreateReservationCommand,
    ExtendReservationCommand,
    RescheduleReservationCommand,
    ShortenReservationCommand,
)
from aris.modules.nova.models import Reservation
from tests.test_availability import RULES, calendar, reservation
from tests.test_gpu_target_facts import NOW
from tests.test_reservation_extension import extend, request
from tests.test_reservation_extension import extending as extending
from tests.test_reservation_notifications import contents, process, setup
from tests.test_reservation_service import KEY, confirm, context, counts, create, denied
from tests.test_reservation_service import booking as booking
from tests.test_reservation_shortening import pending
from tests.test_reservation_shortening import shortening as shortening
from tests.test_reservation_usage_links import query, reader


@pytest.fixture
def moving(shortening, extending):
    service, _, sessions, _, clock, _ = shortening
    bus = CommandService(
        sessions,
        [
            CreateReservationCommand(service),
            ExtendReservationCommand(extending[0]),
            ShortenReservationCommand(service),
            RescheduleReservationCommand(extending[0]),
        ],
        confirmation_key=KEY,
        clock=lambda: clock["now"],
    )
    return service, bus, *shortening[2:]


def change(state, rid, start=45, end=105, version=1, user="alice", key="move"):
    request_body = request(
        rid,
        version=version,
        new_start_at=(NOW + timedelta(minutes=start)).isoformat(),
        end=NOW + timedelta(minutes=end),
    ).model_copy(update={"command": "reservation.reschedule"})
    return state[1].execute(context(state, user, key), request_body)


def window(state, rid):
    with state[2]() as db:
        row = db.get(Reservation, rid)
        return (utc(row.start_at), utc(row.end_at))


def test_replacement_keeps_identity_and_versioned_evidence(moving, settings):
    _, relay, _, _ = setup(moving, settings)
    original = create(moving).result["reservation"]
    rid = original["id"]
    review = change(moving, rid)
    assert counts(moving) == (1, 1, 1, 1)
    result = confirm(moving, review).result
    assert result["assessment_scope"] == "replacement_window"
    assert result["previous_start_at"] == original["start_at"]
    assert result["previous_end_at"] == original["end_at"]
    assert result["reservation"]["id"] == rid and result["reservation"]["version"] == 2
    assert change(moving, rid).duplicate
    assert window(moving, rid) == (NOW + timedelta(minutes=45), NOW + timedelta(minutes=105))
    usage = reader(moving)
    assert usage.resolve(query(moving, rid, version=2, start=46, end=55)).state == "matched"
    assert usage.resolve(query(moving, rid, version=2, end=110)).reason == "WINDOW_NOT_COVERED"
    extend(moving, rid, version=2)
    confirm(moving, pending(moving, rid, minutes=160, version=3))
    assert usage.resolve(query(moving, rid, version=4)).state == "matched"
    process(relay, 4)
    notices = contents(moving[2])
    assert notices["reservation.rescheduled"][1]["title"] == "Reservation rescheduled"
    assert (
        notices["reservation.created"][1]["fields"][1]
        != notices["reservation.rescheduled"][1]["fields"][1]
    )
    assert counts(moving) == (1, 4, 4, 4)


@pytest.mark.parametrize("permission", ["mine", "cancel_own", "create", "extend", "extend_own"])
def test_move_checks_current_permissions(moving, permission):
    rid = create(moving).result["reservation"]["id"]
    review = change(moving, rid)
    with moving[2].begin() as db:
        db.execute(
            delete(RolePermission).where(RolePermission.permission_id == moving[3][permission])
        )
    denied(lambda: confirm(moving, review), "PERMISSION_DENIED")
    assert counts(moving) == (1, 1, 1, 1)


def test_overlap_and_foreign_owner_never_replace_original(moving):
    rid = create(moving).result["reservation"]["id"]
    original = window(moving, rid)
    review = change(moving, rid, start=90, end=155)
    create(moving, user="bob", key="other", start=NOW + timedelta(hours=2))
    denied(lambda: confirm(moving, review), "CONFLICT")
    denied(
        lambda: confirm(moving, change(moving, rid, user="bob", key="foreign"), "bob"), "NOT_FOUND"
    )
    assert window(moving, rid) == original
    assert counts(moving) == (2, 2, 2, 2)


@pytest.mark.parametrize("after_flush", [False, True])
def test_started_during_confirmation_rolls_back(moving, after_flush):
    rid = create(moving).result["reservation"]["id"]
    original = window(moving, rid)
    if not after_flush:
        moving[4]["now"] = original[0] - timedelta(seconds=1)
    review = change(moving, rid, start=80, end=180)

    def advance(*args):
        moving[4]["now"] = original[0]

    if after_flush:
        event.listen(Reservation, "after_update", advance)
    else:
        advance()
    try:
        denied(lambda: confirm(moving, review), "CONFLICT")
    finally:
        if after_flush:
            event.remove(Reservation, "after_update", advance)
    assert window(moving, rid) == original
    assert counts(moving) == (1, 1, 1, 1)


def test_only_other_gpus_count_against_owner_limit(moving):
    moving[0].availability.rules = RULES.model_copy(update={"max_concurrent_gpus": 1})
    rid = create(moving).result["reservation"]["id"]
    with moving[2].begin() as db:
        db.add(reservation(moving[3]["alice"], gpu="GPU-other", start=NOW + timedelta(minutes=120)))
    denied(
        lambda: confirm(moving, change(moving, rid, start=70, end=121)),
        "CONCURRENT_GPU_LIMIT_REACHED",
    )
    assert (
        confirm(moving, change(moving, rid, start=70, end=120, key="adjacent")).state == "succeeded"
    )


def test_new_start_rechecks_maintenance_and_rejects_unchanged_start(moving):
    rid = create(moving).result["reservation"]["id"]
    original = window(moving, rid)
    review = change(moving, rid)
    moving[0].availability._maintenance["GPU-target"] = calendar(
        AvailabilityWindow(start_at=NOW + timedelta(minutes=40), end_at=NOW + timedelta(minutes=50))
    )
    denied(lambda: confirm(moving, review), "POLICY_REJECTED")
    denied(lambda: confirm(moving, change(moving, rid, start=60, key="unchanged")), "CONFLICT")
    assert window(moving, rid) == original and counts(moving) == (1, 1, 1, 1)


def test_postgres_move_and_extension_share_version_lock(moving):
    if moving[5].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL locks")
    rid = create(moving).result["reservation"]["id"]
    reviews = [change(moving, rid), moving[1].execute(context(moving, key="extend"), request(rid))]
    barrier = Barrier(2)

    def attempt(item):
        barrier.wait(timeout=5)
        try:
            return confirm(moving, item).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, reviews)) == ["CONFLICT", "succeeded"]
    assert counts(moving) == (1, 2, 2, 2)
