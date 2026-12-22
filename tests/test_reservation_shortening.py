"""A partial return must never be interpreted as a release or extension."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import delete

from aris.core.access.models import Permission, RolePermission
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.modules.nova.commands import (
    CreateReservationCommand,
    ExtendReservationCommand,
    ShortenReservationCommand,
)
from aris.modules.nova.reservation_schemas import OwnerReservationPreviewQuery
from tests.test_gpu_target_facts import NOW
from tests.test_reservation_extension import extend, request
from tests.test_reservation_extension import extending as extending
from tests.test_reservation_notifications import contents, process, setup
from tests.test_reservation_service import KEY, confirm, context, counts, create, denied
from tests.test_reservation_service import booking as booking
from tests.test_reservation_usage_links import query, reader


@pytest.fixture
def shortening(booking, extending):
    service, _, sessions, ids, clock, _ = booking
    with sessions.begin() as session:
        for name in ("cancel_own", "release_own"):
            ids[name] = str(uuid4())
            session.add(Permission(id=ids[name], name="reservation." + name))
            session.flush()
            session.add(RolePermission(role_id=ids["reader"], permission_id=ids[name]))
    commands = CommandService(
        sessions,
        [
            CreateReservationCommand(service),
            ShortenReservationCommand(service),
            ExtendReservationCommand(extending[0]),
        ],
        confirmation_key=KEY,
        clock=lambda: clock["now"],
    )
    return service, commands, *booking[2:]


def pending(state, rid, minutes=90, key="shorten-one", version=1):
    proposal = request(rid, version=version, end=NOW + timedelta(minutes=minutes)).model_copy(
        update={"command": "reservation.shorten"}
    )
    return state[1].execute(context(state, key=key), proposal)


def test_shortening_then_reextending_checks_real_delta_and_preserves_history(shortening, settings):
    _, relay, _, _ = setup(shortening, settings)
    row = create(shortening).result["reservation"]
    rid = row["id"]
    review = pending(shortening, rid)
    assert counts(shortening) == (1, 1, 1, 1)
    saved = confirm(shortening, review)
    assert saved.result["previous_end_at"] == row["end_at"]
    assert saved.result["reservation"]["start_at"] == row["start_at"]
    assert saved.result["reservation"]["status"] == "confirmed"
    assert pending(shortening, rid).duplicate
    process(relay, 2)
    assert contents(shortening[2])["reservation.shortened"][1]["title"] == "Reservation shortened"
    usage = reader(shortening)
    assert usage.resolve(query(shortening, rid, version=2, end=90)).state == "matched"
    assert usage.resolve(query(shortening, rid, version=2, end=91)).reason == "WINDOW_NOT_COVERED"
    changed = extend(shortening, rid, version=2, end=NOW + timedelta(minutes=105))
    assert changed.result["reservation"]["version"] == 3
    assert usage.resolve(query(shortening, rid, version=3, end=105)).state == "matched"
    denied(lambda: confirm(shortening, pending(shortening, rid, 85, "stale")), "CONFLICT")
    assert counts(shortening) == (1, 3, 3, 3)


@pytest.mark.parametrize("minutes", [59, 60, 120, 121])
def test_only_strictly_inside_original_window(shortening, minutes):
    rid = create(shortening).result["reservation"]["id"]
    denied(lambda: confirm(shortening, pending(shortening, rid, minutes)), "CONFLICT")
    assert counts(shortening) == (1, 1, 1, 1)


@pytest.mark.parametrize("revoked", ["cancel_own", "release_own", "mine", "time"])
def test_recheck_after_preview(shortening, revoked):
    rid = create(shortening).result["reservation"]["id"]
    shortening[4]["now"] = NOW + timedelta(minutes=89, seconds=59)
    review = pending(shortening, rid)
    if revoked == "time":
        shortening[4]["now"] += timedelta(seconds=1)
    else:
        with shortening[2].begin() as session:
            session.execute(
                delete(RolePermission).where(RolePermission.permission_id == shortening[3][revoked])
            )
    denied(
        lambda: confirm(shortening, review),
        "CONFLICT" if revoked == "time" else "PERMISSION_DENIED",
    )
    assert counts(shortening) == (1, 1, 1, 1)


@pytest.mark.parametrize("operation", ["cancel", "release", "shorten"])
def test_preview_never_confuses_release_with_a_target_time(operation):
    with pytest.raises(ValidationError):
        OwnerReservationPreviewQuery.model_validate(
            {
                "operation": operation,
                "reservation_id": uuid4(),
                **({} if operation == "shorten" else {"new_end_at": NOW}),
            }
        )


def test_postgres_two_end_times_only_commit_once(shortening):
    if shortening[5].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL locks")
    rid = create(shortening).result["reservation"]["id"]
    reviews = [pending(shortening, rid, x, "shorten-" + str(x)) for x in (80, 90)]
    barrier = Barrier(2)

    def attempt(item):
        barrier.wait(timeout=5)
        try:
            return confirm(shortening, item).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, reviews)) == ["CONFLICT", "succeeded"]
    assert counts(shortening) == (1, 2, 2, 2)
