"""Real reservation, identity, history and outbox. Fake clock, samples and Slack transport."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from aris.apps.worker.idle_reclaim import IdleRuntime
from aris.core.access.models import ExternalIdentity
from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError, TransportReceipt
from aris.modules.nova import idle_reclaim
from aris.modules.nova.idle_reclaim import IdleReclaimService
from aris.modules.nova.idle_reclaim_repo import IdleReclaimRepository
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.policy_schemas import IdleReclaimRules
from aris.modules.nova.usage_link_repo import ReservationUsageLinkRepository
from aris.modules.nova.usage_link_service import ReservationUsageLinkService
from aris.modules.vega.idle_evidence import IdleEvidence
from aris.modules.vega.models import GpuDevice
from tests.test_availability import calendar
from tests.test_command_intake import NAMESPACE
from tests.test_gpu_target_facts import NOW
from tests.test_reservation_notifications import contents, process, setup
from tests.test_reservation_release import releasing as releasing
from tests.test_reservation_service import booking as booking
from tests.test_reservation_service import counts, create

START = NOW + timedelta(hours=1)
RECEIPT = TransportReceipt(channel_ref="DTEST", message_ref="123.456")
RULE = IdleReclaimRules(
    mode="enabled",
    utilization_below_percent=1,
    observation_seconds=900,
    grace_seconds=600,
    action="release_reservation",
)


class Samples:
    freshness = timedelta(seconds=60)
    missing = False
    broken = False
    locked = False

    def read_in_transaction(self, db, *, node_id, gpu_uuid, since, now, lock=False):
        self.locked = lock
        if self.missing or gpu_uuid == "GPU-busy":
            return None
        return IdleEvidence(
            node_id,
            gpu_uuid,
            "agent",
            1000 if self.broken else 1,
            int((now - START).total_seconds()),
            max(since, START),
            now,
            "a" * 64,
        )


@pytest.fixture
def case(releasing, settings, monkeypatch):
    _, _, sessions, ids, clock, engine = releasing
    _, relay, _, _ = setup(releasing, settings)
    key = create(releasing).result["reservation"]["id"]
    runtime = SimpleNamespace(
        namespace=NAMESPACE,
        nodes=[
            SimpleNamespace(
                node_id="node-a",
                coverage_schedule=SimpleNamespace(calendar=SimpleNamespace(timezone="UTC")),
            )
        ],
    )
    state = SimpleNamespace(
        policy=(uuid4(), NOW, RULE),
        messages=[],
        failure=False,
        key=key,
        db=sessions,
        ids=ids,
        relay=relay,
        engine=engine,
        samples=Samples(),
        clock=clock,
    )
    monkeypatch.setattr(idle_reclaim, "idle_reclaim_in_transaction", lambda *a: state.policy)

    def send(**kw):
        state.messages.append(kw)
        if state.failure:
            raise NotificationDeliveryError("UNKNOWN", outcome_unknown=True)
        return RECEIPT

    state.worker = IdleReclaimService(
        sessions,
        runtime,
        releasing[0].availability.targets,
        state.samples,
        SimpleNamespace(send=send),
        clock=lambda: clock["now"],
    )

    def step(seconds, identifier=key):
        clock["now"] = START + timedelta(seconds=seconds)
        state.worker.tick(identifier)

    state.step = step

    def respond(choice, **kw):
        sent = state.messages[-1]
        return state.worker.respond(
            **{
                "subject": sent["target"],
                "notice_id": sent["notice_id"],
                "receipt": RECEIPT,
                "choice": choice,
                **kw,
            }
        )

    state.respond = respond
    return state


def test_release_after_notice_only_and_valid_history(case, releasing):
    c = case
    c.step(899)
    assert not c.messages
    c.step(900)
    assert len(c.messages) == 1 and c.messages[0]["target"].external_id == "U_alice"
    c.step(1499)
    assert counts(releasing) == (1, 1, 1, 1)
    c.step(1500)
    c.step(1520)
    assert not c.worker.candidates()
    assert c.samples.locked and counts(releasing) == (1, 2, 2, 2)
    with c.db() as db:
        state = IdleReclaimRepository(db).last(c.key)[1]
        assert state.phase == "automatic" and state.checked and state.receipt == RECEIPT
        history = ReservationUsageLinkRepository(db).history(c.key)
        assert len(ReservationUsageLinkService.validated_history(history, UUID(c.key))) == 2
    process(c.relay, 2)
    assert "grace period" in contents(c.db)["reservation.released"][1]["summary"]
    with pytest.raises(DomainError):
        c.respond("keep")


def test_keep_restart_extend_once_and_confirm_immediate_release(case, releasing):
    c = case
    c.step(900)
    first = c.messages[0]["notice_id"]
    c.step(930)
    assert "重新" in c.respond("keep")
    with pytest.raises(DomainError):
        c.respond("release")
    c.step(1829)
    assert len(c.messages) == 1
    c.step(1830)
    assert len(c.messages) == 2
    c.step(1840)
    with pytest.raises(DomainError):
        c.respond("release", notice_id=first)
    assert "10 分钟" in c.respond("extend")
    with pytest.raises(DomainError):
        c.respond("extend")
    c.step(2450)
    assert counts(releasing) == (1, 1, 1, 1)
    assert "已释放" in c.respond("release")
    assert counts(releasing) == (1, 2, 2, 2)
    with c.db() as db:
        assert (
            db.scalar(select(ReservationEvent.actor).where(ReservationEvent.version == 2))
            == c.ids["alice"]
        )
    process(c.relay, 2)


@pytest.mark.parametrize(
    "condition",
    [
        "offline",
        "gap",
        "restart",
        "delayed",
        "disabled",
        "new_policy",
        "changed",
        "identity",
        "busy",
    ],
)
def test_no_release_without_continuity_and_current_authority(case, releasing, condition):
    c = case
    c.step(900)
    if condition == "offline":
        c.samples.missing = True
    if condition == "gap":
        c.samples.broken = True
    if condition == "restart":
        c.worker.available_since = START + timedelta(seconds=1250)
    if condition == "disabled":
        c.policy = None
    if condition == "new_policy":
        c.policy = (uuid4(), NOW, RULE)
    if condition == "changed":
        with c.db.begin() as db:
            db.get(Reservation, c.key).end_at += timedelta(minutes=1)
    if condition == "identity":
        with c.db.begin() as db:
            db.scalar(
                select(ExternalIdentity).where(ExternalIdentity.user_id == c.ids["alice"])
            ).external_id = "U_changed"
    if condition == "busy":
        c.samples.missing = True
        c.step(1100)
        with pytest.raises(DomainError):
            c.respond("release")
    c.step(1621 if condition == "delayed" else 1500)
    assert counts(releasing) == (1, 1, 1, 1)


def test_transport_failure_or_wrong_binding_never_authorizes_release(case, releasing):
    c = case
    c.failure = True
    with pytest.raises(NotificationDeliveryError):
        c.step(900)
    c.step(1500)
    assert counts(releasing) == (1, 1, 1, 1)
    with pytest.raises(DomainError):
        c.respond("release")
    c.failure = False
    c.step(1810)
    c.step(1820)
    with pytest.raises(DomainError):
        c.respond("release", receipt=TransportReceipt(channel_ref="DOTHER", message_ref="123.456"))
    with pytest.raises(DomainError):
        c.respond(
            "keep", subject=c.messages[-1]["target"].model_copy(update={"external_id": "U_bob"})
        )
    c.clock["now"] = START + timedelta(seconds=2410)
    with pytest.raises(DomainError):
        c.respond("extend")


def test_existing_bookings_not_retroactive(case):
    case.policy = (uuid4(), START + timedelta(seconds=1), RULE)
    case.step(1600)
    assert not case.messages


def test_one_gpu_busy_does_not_protect_other_card(case, releasing):
    c = case
    with c.db.begin() as db:
        db.add(
            GpuDevice(
                gpu_uuid="GPU-busy",
                node_id="node-a",
                index=1,
                model="Fixture",
                memory_total_mib=49152,
                memory_used_mib=10000,
                utilization_percent=40,
                temperature_c=50,
                present=True,
            )
        )
    releasing[0].availability._maintenance["GPU-busy"] = calendar(gpu="GPU-busy")
    other = create(releasing, key="other", gpu_uuid="GPU-busy").result["reservation"]["id"]
    for t in (900, 1500):
        c.step(t, other)
        c.step(t)
    assert len(c.messages) == 1 and c.messages[0]["gpu_index"] == 0
    assert c.worker.candidates() == (other,)


def test_two_workers_only_claim_and_release_once(case, releasing):
    c = case
    if c.engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    with ThreadPoolExecutor(2) as pool:
        for t in (900, 1500):
            list(pool.map(c.step, [t, t]))
    assert len(c.messages) == 1 and counts(releasing) == (1, 2, 2, 2)


def test_one_failed_delivery_does_not_invalidate_another_notice(case, monkeypatch):
    worker = case.worker
    runtime = IdleRuntime(worker)
    initial = worker.available_since
    case.clock["now"] = START + timedelta(seconds=900)
    seen = []

    def tick(identifier):
        seen.append(identifier)
        if identifier == "failed":
            raise NotificationDeliveryError("UNKNOWN", outcome_unknown=True)
        runtime.stop.set()

    monkeypatch.setattr(worker, "candidates", lambda: ("failed", case.key))
    monkeypatch.setattr(worker, "tick", tick)
    asyncio.run(runtime.run())
    assert seen == ["failed", case.key]
    assert worker.available_since == initial
