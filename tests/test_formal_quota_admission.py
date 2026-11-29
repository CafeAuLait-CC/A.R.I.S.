from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr, TypeAdapter, ValidationError
from sqlalchemy import delete, select

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import AccessScope
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.modules.lyra.current_period_service import CurrentPeriodCoverageService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.quota_capture_service import CurrentQuotaCaptureService
from aris.modules.nova.availability import AvailabilityService
from aris.modules.nova.availability_schemas import AvailabilityQuery, MaintenanceCoverage
from aris.modules.nova.commands import CreateReservationCommand, ExtendReservationCommand
from aris.modules.nova.extension import ReservationExtensionService
from aris.modules.nova.models import ReservationEvent
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementQuery
from aris.modules.nova.policy_units import policy_quota_window
from aris.modules.nova.quota_admission import FormalQuotaAdmissionService
from aris.modules.nova.quota_admission_schemas import (
    FormalQuotaAdmissionEvidence,
    QuotaAdmissionEvidence,
    UnlimitedQuotaAdmissionEvidence,
)
from aris.modules.nova.reservation_schemas import CreationEvidence
from aris.modules.nova.reservation_service import ReservationService
from aris.modules.vega.target_schemas import GpuTargetFact, NodeGpuInventoryFact
from tests.test_policy_enforcement import (
    adjustments,
    admin_state,
    approval,
    approval_review,
    catalog_state,
    closed,
    command_state,
    confirmed,
    coverage,
    derivations,
    enforcer,
    evidence,
    history_state,
    history_surface,
    ledger,
    publication,
    recording,
    review_surface,
    waiting,
    windows,
)

__all__ = [
    "adjustments",
    "admin_state",
    "approval",
    "approval_review",
    "catalog_state",
    "closed",
    "command_state",
    "coverage",
    "derivations",
    "evidence",
    "history_state",
    "history_surface",
    "ledger",
    "publication",
    "recording",
    "review_surface",
    "windows",
]


def booking_source(publication, coverage):
    f = enforcer(publication, coverage)
    assert confirmed(f, waiting(f)).state == "succeeded"
    runtime = f.service.requirements.runtime
    sessions, clock = f.service.sessions, f.p.service.catalog.clock
    method = runtime.nodes[0]
    cfg = method.coverage_schedule.configuration
    ids = cfg.gpu_uuids

    def inventory(db, query):
        return NodeGpuInventoryFact(node_id=query.node_id, gpu_uuids=ids, generated_at=clock())

    def target(db, query):
        now = clock()
        return GpuTargetFact(
            generated_at=now,
            gpu_uuid=query.gpu_uuid,
            node_id=method.node_id,
            present=True,
            node_status="ONLINE",
            telemetry_status="CURRENT",
            observed_at=now,
            received_at=now,
            last_seen_at=now,
            last_received_at=now,
            telemetry_seq=10,
        )

    targets = SimpleNamespace(gpu_in_transaction=target, node_inventory_in_transaction=inventory)
    capture = CurrentQuotaCaptureService(
        IndexedUsageHistoryService(sessions, clock=clock),
        CurrentPeriodCoverageService(sessions, clock=clock),
        (cfg,),
        clock=clock,
    )
    guard = FormalQuotaAdmissionService(runtime, capture, targets, clock=clock)
    now = clock()
    source = f.p.service.catalog.exact(f.p.actor, f.query.source).source
    week = policy_quota_window(source.spec, now)
    start = week.end_at + timedelta(hours=1)
    maintenance = tuple(
        MaintenanceCoverage(
            gpu_uuid=gpu, coverage={"start_at": now, "end_at": now + timedelta(days=14)}, windows=()
        )
        for gpu in ids
    )
    availability = AvailabilityService(
        sessions, targets, rules=runtime.rules, maintenance=maintenance, clock=clock
    )
    create = ReservationService(sessions, availability, quota_admission=guard)
    extend = ReservationExtensionService(sessions, availability, quota_admission=guard)
    with sessions.begin() as db:
        role = str(uuid4())
        db.add(Role(id=role, name="fixture-formal-booker-" + role))
        db.flush()
        for name in (
            "reservation.create",
            "reservation.extend",
            "reservation.extend_own",
            "usage.read_own",
        ):
            permission = db.scalar(select(Permission.id).where(Permission.name == name))
            if permission is None:
                permission = str(uuid4())
                db.add(Permission(id=permission, name=name))
                db.flush()
            db.add(RolePermission(role_id=role, permission_id=permission))
        for scope in (
            AccessScope(type="node", id=method.node_id),
            AccessScope(type="global", id="*"),
        ):
            db.add(
                RoleBinding(
                    id=str(uuid4()),
                    user_id=str(f.p.actor.actor_id),
                    role_id=role,
                    scope_type=scope.type,
                    scope_id=scope.id,
                )
            )
    bus = CommandService(
        sessions,
        [CreateReservationCommand(create), ExtendReservationCommand(extend)],
        confirmation_key=SecretStr("fixture-formal-booking-key-123456789012345"),
        clock=clock,
    )
    return SimpleNamespace(
        f=f,
        guard=guard,
        create=create,
        extend=extend,
        bus=bus,
        start=start,
        gpu=ids[0],
        node=method.node_id,
        targets=targets,
    )


def run(b, name, parameters, scope):
    context = CommandContext(
        actor_id=b.f.p.actor.actor_id, request_id="formal-booking", idempotency_key=str(uuid4())
    )
    pending = b.bus.execute(
        context, CommandRequest(command=name, scope=scope, parameters=parameters)
    )
    return b.bus.confirm(
        b.f.p.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
    )


def create_booking(b, start=None):
    start = start or b.start
    return run(
        b,
        "reservation.create",
        {
            "gpu_uuid": b.gpu,
            "start_at": start.isoformat(),
            "end_at": (start + timedelta(minutes=10)).isoformat(),
            "purpose": "Formal quota fixture",
        },
        AccessScope(type="node", id=b.node),
    )


def test_formal_future_week_create_extend_and_disable_preserve_creation_source(
    publication, coverage, monkeypatch
):
    b = booking_source(publication, coverage)
    first = create_booking(b)
    view = first.result["reservation"]
    assert view["policy_version"] is not None
    sessions = b.f.service.sessions
    with sessions() as db:
        payload = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == view["id"], ReservationEvent.version == 1
            )
        )
        proof = CreationEvidence.model_validate(payload).quota_admission
    assert (
        proof.basis == "period_not_started" and proof.usage_upper_bound_gpu_seconds.numerator == 0
    )
    assert not proof.reservation_precharge
    assert str(proof.source_id) == view["policy_version"]
    end = b.start + timedelta(minutes=15)
    second = run(
        b,
        "reservation.extend",
        {
            "reservation_id": view["id"],
            "expected_version": 1,
            "new_end_at": end.isoformat(),
            "reason": "Fixture extension",
        },
        AccessScope(type="global", id="*"),
    )
    assert second.result["reservation"]["policy_version"] == view["policy_version"]
    with sessions() as db:
        extended = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == view["id"], ReservationEvent.version == 2
            )
        )
        delta = QuotaAdmissionEvidence.model_validate(extended["quota_admission"])
    assert delta.query.start_at == b.start + timedelta(minutes=10) and delta.query.end_at == end
    assert delta.enforcement == proof.enforcement
    with sessions.begin() as db:
        value = b.guard.begin_in_transaction(db, b.f.p.actor, b.node, delta.query)
        with pytest.raises(DomainError) as reached:
            b.guard._proof(db, replace(value, minimum=Fraction(1), upper=Fraction(1)))
        assert reached.value.code == "GPU_QUOTA_REACHED"
        with monkeypatch.context() as patch:
            patch.setattr(
                b.guard, "clock", lambda: value.period.start_at + timedelta(microseconds=500000)
            )
            boundary = b.guard._proof(db, value)
            assert (
                boundary.after_capture_capacity_gpu_microseconds
                == boundary.configured_gpu_count * 500000
            )
            assert boundary.usage_upper_bound_gpu_seconds.numerator > 0
            patch.setattr(b.guard, "clock", lambda: value.period.start_at + timedelta(seconds=1))
            with pytest.raises(DomainError) as uncertain:
                b.guard._proof(db, value)
            assert uncertain.value.code == "QUOTA_NOT_READY"
    current = b.f.service.history(b.f.p.actor, b.f.query.name).current
    disable = PolicyEnforcementQuery(
        name=b.f.query.name,
        enabled=False,
        expected_requirements_fingerprint=b.f.service.requirements.fingerprint,
        expected_current=current.reference,
    )
    assert confirmed(b.f, waiting(b.f, disable)).state == "succeeded"
    third = run(
        b,
        "reservation.extend",
        {
            "reservation_id": view["id"],
            "expected_version": 2,
            "new_end_at": (end + timedelta(minutes=5)).isoformat(),
            "reason": "After disable",
        },
        AccessScope(type="global", id="*"),
    )
    assert third.result["reservation"]["policy_version"] == view["policy_version"]
    with sessions() as db:
        old = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == view["id"], ReservationEvent.version == 1
            )
        )
    assert old == payload


def test_formal_current_uncertainty_and_unconfigured_inventory_never_create_success(
    publication, coverage
):
    b = booking_source(publication, coverage)
    now = b.f.p.service.catalog.clock()
    with b.f.service.sessions.begin() as db, pytest.raises(DomainError) as unknown:
        transaction_budget(db, 500, 1000, 20000)
        b.guard.begin_in_transaction(
            db,
            b.f.p.actor,
            b.node,
            AvailabilityQuery(
                gpu_uuid=b.gpu, start_at=now + timedelta(hours=1), end_at=now + timedelta(hours=2)
            ),
        )
    assert unknown.value.code == "QUOTA_NOT_READY"
    with b.f.service.sessions() as db:
        assert db.scalar(select(ReservationEvent).limit(1)) is None
    b.targets.node_inventory_in_transaction = lambda db, query: NodeGpuInventoryFact(
        node_id=b.node, gpu_uuids=tuple(sorted((b.gpu, "GPU-new-unconfigured"))), generated_at=now
    )
    with pytest.raises(DomainError) as unconfigured:
        create_booking(b)
    assert unconfigured.value.code == "QUOTA_NOT_READY"


@pytest.mark.parametrize("approval", ["unlimited"], indirect=True)
def test_unlimited_admission_keeps_real_source_without_fabricating_usage(
    publication, coverage, monkeypatch
):
    b = booking_source(publication, coverage)
    now = b.f.p.service.catalog.clock()

    def not_needed(*args):
        pytest.fail("Unlimited admission must not capture or verify a usage balance")

    monkeypatch.setattr(b.guard.captures, "capture_in_transaction", not_needed)
    monkeypatch.setattr(b.guard.captures, "verify_in_transaction", not_needed)
    first = create_booking(b, now + timedelta(hours=1))
    view = first.result["reservation"]
    with b.f.service.sessions() as db:
        payload = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == view["id"], ReservationEvent.version == 1
            )
        )
    proof = CreationEvidence.model_validate(payload).quota_admission
    assert isinstance(proof, UnlimitedQuotaAdmissionEvidence)
    assert proof.usage_assessed is False and proof.reservation_precharge is False
    assert str(proof.source_id) == view["policy_version"]
    assert proof.period.start_at <= now < proof.period.end_at
    saved = proof.model_dump(mode="json")
    assert (
        not {"ledger", "inputs_fingerprint", "minimum_used_gpu_seconds", "captured_until"}
        & saved.keys()
    )
    for field, value in (
        ("usage_assessed", True),
        ("limit", {"kind": "limited", "gpu_seconds": 1}),
        ("owner_id", str(uuid4())),
    ):
        with pytest.raises(ValidationError):
            TypeAdapter(FormalQuotaAdmissionEvidence).validate_python({**saved, field: value})
    end = proof.query.end_at + timedelta(minutes=5)
    changed = run(
        b,
        "reservation.extend",
        {
            "reservation_id": view["id"],
            "expected_version": 1,
            "new_end_at": end.isoformat(),
            "reason": "Unlimited fixture extension",
        },
        AccessScope(type="global", id="*"),
    )
    assert changed.result["reservation"]["policy_version"] == view["policy_version"]
    with b.f.service.sessions() as db:
        extended = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == view["id"], ReservationEvent.version == 2
            )
        )
    delta = TypeAdapter(FormalQuotaAdmissionEvidence).validate_python(extended["quota_admission"])
    assert delta.basis == "unlimited" and delta.query.start_at == proof.query.end_at
    assert delta.query.end_at == end and delta.enforcement == proof.enforcement
    # Lack of a ceiling never overrides a real reservation conflict.
    with pytest.raises(DomainError) as overlap:
        create_booking(b, proof.query.start_at)
    assert overlap.value.code == "CONFLICT"
    # Current authorization is still mandatory even when usage was not consulted.
    with b.f.service.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(b.f.p.actor.actor_id)))
    with pytest.raises(DomainError) as denied:
        create_booking(b, end + timedelta(minutes=5))
    assert denied.value.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("approval", ["unlimited"], indirect=True)
def test_unlimited_next_week_retains_inventory_period_and_current_selection_guards(
    publication, coverage, monkeypatch
):
    b = booking_source(publication, coverage)
    query = AvailabilityQuery(
        gpu_uuid=b.gpu, start_at=b.start, end_at=b.start + timedelta(minutes=10)
    )
    with b.f.service.sessions.begin() as db:
        value = b.guard.begin_in_transaction(db, b.f.p.actor, b.node, query)
        proof = b.guard.finish_in_transaction(db, value)
        assert isinstance(proof, UnlimitedQuotaAdmissionEvidence)
        assert proof.period.start_at <= b.start < proof.period.end_at
        assert proof.assessed_at < proof.period.start_at
        assert (
            b.guard._proof(db, replace(value, minimum=Fraction(10**12), upper=Fraction(10**12)))
            == proof
        )
        with monkeypatch.context() as patch:
            patch.setattr(b.guard, "_current", lambda db: None)
            with pytest.raises(DomainError) as stale:
                b.guard.finish_in_transaction(db, value)
            assert stale.value.code == "QUOTA_NOT_READY"
        with monkeypatch.context() as patch:
            patch.setattr(b.guard, "clock", lambda: proof.period.end_at)
            with pytest.raises(DomainError) as late:
                b.guard.finish_in_transaction(db, value)
            assert late.value.code == "QUOTA_NOT_READY"
    now = b.f.p.service.catalog.clock()
    b.targets.node_inventory_in_transaction = lambda db, query: NodeGpuInventoryFact(
        node_id=b.node, gpu_uuids=tuple(sorted((b.gpu, "GPU-new-unconfigured"))), generated_at=now
    )
    with pytest.raises(DomainError) as unconfigured:
        create_booking(b)
    assert unconfigured.value.code == "QUOTA_NOT_READY"
