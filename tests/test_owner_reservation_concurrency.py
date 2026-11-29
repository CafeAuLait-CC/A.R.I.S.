from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from aris.core.access.models import RoleBinding
from aris.core.access.schemas import AccessScope
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.repo import ReservationRepository
from aris.modules.nova.reservation_schemas import CreationEvidence
from aris.modules.vega.models import GpuDevice
from tests.test_availability import RULES, calendar
from tests.test_gpu_target_facts import NOW
from tests.test_reservation_extension import extend, extending, pending
from tests.test_reservation_service import (
    booking,
    confirm,
    context,
    counts,
    create,
    denied,
    request,
)

__all__ = ["booking", "extending"]


def configured(state):
    availability = state[0].availability
    availability.rules = RULES.model_copy(update={"max_concurrent_gpus": 2})
    with state[2].begin() as db:
        for gpu, node, index in (
            ("GPU-b", "node-a", 1),
            ("GPU-c", "node-b", 0),
            ("GPU-d", "node-b", 1),
        ):
            db.add(
                GpuDevice(
                    gpu_uuid=gpu,
                    node_id=node,
                    index=index,
                    model="Fixture",
                    memory_total_mib=49152,
                    memory_used_mib=0,
                    utilization_percent=0,
                    temperature_c=40,
                    present=True,
                )
            )
            availability._maintenance[gpu] = calendar(gpu=gpu)
        for user in ("alice", "bob"):
            db.add(
                RoleBinding(
                    id=str(uuid4()),
                    user_id=state[3][user],
                    role_id=state[3]["creator"],
                    scope_type="node",
                    scope_id="node-b",
                )
            )


def hours(value):
    return NOW + timedelta(hours=value)


def arguments(gpu, start=1, end=2):
    return dict(
        gpu_uuid=gpu,
        start=hours(start),
        end=hours(end),
        scope=AccessScope(type="node", id="node-b" if gpu in {"GPU-c", "GPU-d"} else "node-a"),
    )


def test_owner_limit_counts_peak_across_nodes_and_keeps_other_users_independent(booking):
    configured(booking)
    create(booking)
    create(booking, key="sequential-first", **arguments("GPU-b", 1, 1.5))
    second = create(booking, key="sequential-second", **arguments("GPU-c", 1.5, 2))
    before = counts(booking)
    denied(
        lambda: create(booking, key="third-overlap", **arguments("GPU-d", 1.25, 1.75)),
        "CONCURRENT_GPU_LIMIT_REACHED",
    )
    assert counts(booking) == before
    create(booking, user="bob", key="other-owner", **arguments("GPU-d", 1.25, 1.75))
    with booking[2]() as db:
        event = db.scalar(
            select(ReservationEvent).where(
                ReservationEvent.reservation_id == second.result["reservation"]["id"]
            )
        )
        proof = CreationEvidence.model_validate(event.payload)
        assert str(proof.owner_concurrency.owner_id) == booking[3]["alice"]
        assert proof.owner_concurrency.maximum == proof.owner_concurrency.requested_peak == 2
        assert proof.owner_concurrency.source_intervals == 1
    assert "max_concurrent_gpus" not in RULES.model_dump()


def test_current_rule_reader_controls_cross_node_concurrency_without_rewriting_history(booking):
    from types import SimpleNamespace

    configured(booking)
    availability = booking[0].availability
    active = {"rules": availability.rules.model_copy(update={"max_concurrent_gpus": 1})}
    availability.rules_reader = SimpleNamespace(
        rules_in_transaction=lambda db, **kwargs: active["rules"]
    )
    first = create(booking).result["reservation"]["id"]
    before = counts(booking)
    denied(
        lambda: create(booking, key="dynamic-second-denied", **arguments("GPU-c")),
        "CONCURRENT_GPU_LIMIT_REACHED",
    )
    assert counts(booking) == before
    active["rules"] = availability.rules
    second = create(booking, key="dynamic-second-allowed", **arguments("GPU-c")).result[
        "reservation"
    ]["id"]
    with booking[2]() as db:
        proofs = [
            CreationEvidence.model_validate(
                db.scalar(
                    select(ReservationEvent.payload).where(
                        ReservationEvent.reservation_id == rid, ReservationEvent.version == 1
                    )
                )
            )
            for rid in (first, second)
        ]
    assert [proof.owner_concurrency.maximum for proof in proofs] == [1, 2]


def test_extension_checks_only_added_time_without_counting_itself_twice(extending):
    configured(extending)
    original = create(extending).result["reservation"]["id"]
    create(extending, key="old-parallel", **arguments("GPU-b"))
    create(extending, key="next-slot", **arguments("GPU-c", 2, 3))
    done = extend(extending, original)
    assert done.state == "succeeded"
    create(extending, key="future-one", **arguments("GPU-b", 3, 4))
    create(extending, key="future-two", **arguments("GPU-d", 3, 4))
    before = counts(extending)
    denied(
        lambda: extend(extending, original, key="cannot-add-third", version=2, end=hours(4)),
        "CONCURRENT_GPU_LIMIT_REACHED",
    )
    assert counts(extending) == before
    with extending[2]() as db:
        row = db.get(Reservation, original)
        assert utc(row.end_at) == hours(3)
        event = db.scalar(
            select(ReservationEvent).where(
                ReservationEvent.reservation_id == original, ReservationEvent.version == 2
            )
        )
        assert event.payload["owner_concurrency"]["requested_peak"] == 2


def run_race(state, first, second):
    if state[5].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL owner locks and READ COMMITTED snapshots")
    barrier = Barrier(2)

    def attempt(waiting):
        barrier.wait(timeout=5)
        try:
            return confirm(state, waiting).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, (first, second)))
    assert sorted(outcomes) == ["CONCURRENT_GPU_LIMIT_REACHED", "succeeded"]


def test_concurrent_creates_on_different_nodes_cannot_both_take_the_last_slot(booking):
    configured(booking)
    create(booking)
    first = booking[1].execute(context(booking, key="node-a-race"), request(**arguments("GPU-b")))
    second = booking[1].execute(context(booking, key="node-b-race"), request(**arguments("GPU-c")))
    run_race(booking, first, second)
    assert counts(booking) == (2, 2, 2, 2)
    with booking[2]() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        denied(lambda: ReservationRepository(db).lock_owner(booking[3]["alice"]), "NOT_EVALUATED")


def test_create_and_extend_share_the_same_owner_limit_lock(extending):
    configured(extending)
    original = create(extending).result["reservation"]["id"]
    create(extending, key="next-slot", **arguments("GPU-b", 2, 3))
    first = pending(extending, original)
    second = extending[1].execute(
        context(extending, key="create-against-extend"), request(**arguments("GPU-c", 2, 3))
    )
    run_race(extending, first, second)
    with extending[2]() as db:
        rows = db.scalars(select(Reservation)).all()
        overlapping = [row for row in rows if row.start_at < hours(3) and row.end_at > hours(2)]
        assert len(overlapping) == 2
