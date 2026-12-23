from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr, TypeAdapter, ValidationError
from sqlalchemy import delete, select

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.modules.lyra.current_period_service import CurrentPeriodCoverageService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.quota_capture_service import CurrentQuotaCaptureService
from aris.modules.nova.availability import AvailabilityService
from aris.modules.nova.availability_schemas import (
    AvailabilityQuery,
    BasicReservationRules,
    MaintenanceCoverage,
)
from aris.modules.nova.commands import (
    CreateReservationCommand,
    ExtendReservationCommand,
    RescheduleReservationCommand,
)
from aris.modules.nova.extension import ReservationExtensionService
from aris.modules.nova.models import ReservationEvent
from aris.modules.nova.policy_enforcement_repo import PolicyEnforcementRepository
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


def booking_source(publication, coverage, *, fallback_rules=None):
    f = enforcer(publication, coverage, fallback_rules=fallback_rules)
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
    guard = FormalQuotaAdmissionService(
        runtime, capture, targets, roles=AccessService(sessions), clock=clock
    )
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
        sessions,
        targets,
        rules=runtime.rules,
        rules_reader=guard,
        maintenance=maintenance,
        clock=clock,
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
            "reservation.cancel_own",
            "reservation.mine",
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
        [
            CreateReservationCommand(create),
            ExtendReservationCommand(extend),
            RescheduleReservationCommand(extend),
        ],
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


def test_reschedule_uses_entire_new_window_and_rechecks_new_week(
    publication, coverage, monkeypatch
):
    b = booking_source(publication, coverage)
    # The direct confirmation fixture skips CommandWorker._budget. Current-week
    # Lyra capture requires the same bounded transaction as a live worker.
    reschedule = b.extend.reschedule_in_transaction

    def bounded(db, *args):
        transaction_budget(db, 500, 1000, 20000)
        return reschedule(db, *args)

    monkeypatch.setattr(b.extend, "reschedule_in_transaction", bounded)
    original = create_booking(b).result["reservation"]

    def move(start):
        return run(
            b,
            "reservation.reschedule",
            {
                "reservation_id": original["id"],
                "expected_version": 1,
                "new_start_at": start.isoformat(),
                "new_end_at": (start + timedelta(minutes=8)).isoformat(),
                "reason": "Change window",
            },
            AccessScope(type="global", id="*"),
        )

    with pytest.raises(DomainError) as unknown:
        move(b.f.p.service.catalog.clock() + timedelta(hours=1))
    assert unknown.value.code == "QUOTA_NOT_READY"
    start = b.start + timedelta(minutes=2)
    moved = move(start)
    assert moved.result["reservation"]["id"] == original["id"]
    with b.f.service.sessions() as db:
        body = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == original["id"], ReservationEvent.version == 2
            )
        )
        proof = QuotaAdmissionEvidence.model_validate(body["quota_admission"])
        assert proof.query.start_at == start and proof.query.end_at == start + timedelta(minutes=8)
        assert proof.basis == "period_not_started" and not proof.reservation_precharge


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


@pytest.mark.parametrize("approval", ["dynamic_rules"], indirect=True)
def test_selected_reservation_parameters_apply_to_create_extend_and_disable(publication, coverage):
    fallback = BasicReservationRules(
        max_duration_seconds=86400,
        min_notice_seconds=60,
        max_advance_seconds=604800,
        max_concurrent_gpus=2,
    )
    b = booking_source(publication, coverage, fallback_rules=fallback)
    sessions, now = b.f.service.sessions, b.f.p.service.catalog.clock()
    with sessions() as db:
        rules = b.create.availability.rules_in_transaction(db)
    assert (
        rules != fallback and rules.max_concurrent_gpus == 1 and rules.max_duration_seconds == 1200
    )
    for start, end, reason in (
        (now + timedelta(hours=1), now + timedelta(hours=2), "WINDOW_TOO_LONG"),
        (now + timedelta(seconds=60), now + timedelta(minutes=11), "NOTICE_TOO_SHORT"),
        (now + timedelta(days=3), now + timedelta(days=3, minutes=10), "TOO_FAR_AHEAD"),
    ):
        with pytest.raises(DomainError) as rejected:
            run(
                b,
                "reservation.create",
                {
                    "gpu_uuid": b.gpu,
                    "start_at": start.isoformat(),
                    "end_at": end.isoformat(),
                    "purpose": "Dynamic rule rejection",
                },
                AccessScope(type="node", id=b.node),
            )
        assert rejected.value.message == reason
    made = create_booking(b, now + timedelta(hours=1)).result["reservation"]
    with sessions() as db:
        original = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == made["id"], ReservationEvent.version == 1
            )
        )
        creation = CreationEvidence.model_validate(original)
    assert creation.assessment.rules_snapshot == rules and creation.owner_concurrency.maximum == 1
    start = creation.reservation.start_at
    changed = run(
        b,
        "reservation.extend",
        {
            "reservation_id": made["id"],
            "expected_version": 1,
            "new_end_at": (start + timedelta(minutes=15)).isoformat(),
            "reason": "Current formal rules",
        },
        AccessScope(type="global", id="*"),
    )
    assert changed.result["reservation"]["version"] == 2
    with pytest.raises(DomainError) as too_long:
        run(
            b,
            "reservation.extend",
            {
                "reservation_id": made["id"],
                "expected_version": 2,
                "new_end_at": (start + timedelta(minutes=25)).isoformat(),
                "reason": "Total duration rejected",
            },
            AccessScope(type="global", id="*"),
        )
    assert too_long.value.message == "TOTAL_WINDOW_TOO_LONG"
    current = b.f.service.history(b.f.p.actor, b.f.query.name).current
    disable = PolicyEnforcementQuery(
        name=b.f.query.name,
        enabled=False,
        expected_requirements_fingerprint=b.f.service.requirements.fingerprint,
        expected_current=current.reference,
    )
    assert confirmed(b.f, waiting(b.f, disable)).state == "succeeded"
    with sessions() as db:
        assert b.create.availability.rules_in_transaction(db) == fallback
    resumed = run(
        b,
        "reservation.extend",
        {
            "reservation_id": made["id"],
            "expected_version": 2,
            "new_end_at": (start + timedelta(minutes=25)).isoformat(),
            "reason": "Explicit fallback after disable",
        },
        AccessScope(type="global", id="*"),
    )
    assert resumed.result["reservation"]["policy_version"] == made["policy_version"]
    with sessions() as db:
        assert (
            db.scalar(
                select(ReservationEvent.payload).where(
                    ReservationEvent.reservation_id == made["id"], ReservationEvent.version == 1
                )
            )
            == original
        )
        last = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == made["id"], ReservationEvent.version == 3
            )
        )
    assert "quota_admission" not in last and last["assessment"][
        "rules_snapshot"
    ] == fallback.model_dump(mode="json")


@pytest.mark.parametrize("approval", ["dynamic_rules"], indirect=True)
def test_current_rules_channel_prevents_policy_switch_during_a_booking_transaction(
    publication, coverage, monkeypatch
):
    fallback = BasicReservationRules(
        max_duration_seconds=86400,
        min_notice_seconds=60,
        max_advance_seconds=604800,
        max_concurrent_gpus=2,
    )
    b = booking_source(publication, coverage, fallback_rules=fallback)
    sessions = b.f.service.sessions
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires shared formal rules channel locks")
    current = b.f.service.history(b.f.p.actor, b.f.query.name).current
    disable = PolicyEnforcementQuery(
        name=b.f.query.name,
        enabled=False,
        expected_requirements_fingerprint=b.f.service.requirements.fingerprint,
        expected_current=current.reference,
    )
    proposal = waiting(b.f, disable)
    entered = Event()
    old = PolicyEnforcementRepository.lock_channel

    def lock(repo, namespace, name, *, shared=False):
        if not shared:
            entered.set()
        return old(repo, namespace, name, shared=shared)

    monkeypatch.setattr(PolicyEnforcementRepository, "lock_channel", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as db:
            rules = b.guard.rules_in_transaction(db)
            future = pool.submit(confirmed, b.f, proposal)
            assert entered.wait(timeout=5) and not future.done()
            assert b.guard.rules_in_transaction(db) == rules and rules != fallback
        assert future.result(timeout=5).state == "succeeded"
    with sessions() as db:
        assert b.guard.rules_in_transaction(db) == fallback


@pytest.mark.parametrize("approval", ["global_roles"], indirect=True)
def test_formal_role_priority_and_downgrade_apply_current_limits_without_resetting_history(
    publication, coverage
):
    with publication.service.sessions.begin() as db:
        lower = db.scalar(select(Role.id).where(Role.name == "fixture-profile-editor"))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(publication.actor.actor_id),
                role_id=lower,
                scope_type="global",
                scope_id="*",
            )
        )
    b = booking_source(publication, coverage)
    sessions, now = b.f.service.sessions, b.f.p.service.catalog.clock()
    start = now + timedelta(hours=1)
    params = {
        "gpu_uuid": b.gpu,
        "start_at": start.isoformat(),
        "end_at": (start + timedelta(minutes=30)).isoformat(),
        "purpose": "Explicit global role",
    }
    query = AvailabilityQuery(**{key: params[key] for key in ("gpu_uuid", "start_at", "end_at")})
    assert b.create.availability.assess(query).code == "POLICY_REJECTED"
    assert b.create.availability.assess(query, actor_id=b.f.p.actor.actor_id).code == "AVAILABLE"
    made = run(b, "reservation.create", params, AccessScope(type="node", id=b.node)).result[
        "reservation"
    ]
    with sessions() as db:
        original = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == made["id"], ReservationEvent.version == 1
            )
        )
    proof = CreationEvidence.model_validate(original)
    assert (
        proof.quota_admission.basis == "unlimited"
        and proof.quota_admission.role_context.selected_role == "fixture-secondary-approver"
    )
    assert proof.quota_admission.role_context.facts.matched_roles == (
        "fixture-profile-editor",
        "fixture-secondary-approver",
    )
    assert (
        proof.owner_concurrency.maximum == 2
        and proof.assessment.rules_snapshot.max_duration_seconds == 3600
    )
    changed = run(
        b,
        "reservation.extend",
        {
            "reservation_id": made["id"],
            "expected_version": 1,
            "new_end_at": (start + timedelta(minutes=45)).isoformat(),
            "reason": "Role duration",
        },
        AccessScope(type="global", id="*"),
    )
    assert changed.result["reservation"]["version"] == 2
    with sessions.begin() as db:
        secondary = db.scalar(select(Role.id).where(Role.name == "fixture-secondary-approver"))
        db.execute(
            delete(RoleBinding).where(
                RoleBinding.user_id == str(b.f.p.actor.actor_id), RoleBinding.role_id == secondary
            )
        )
    with pytest.raises(DomainError) as shorter:
        run(
            b,
            "reservation.extend",
            {
                "reservation_id": made["id"],
                "expected_version": 2,
                "new_end_at": (start + timedelta(minutes=50)).isoformat(),
                "reason": "New lower role",
            },
            AccessScope(type="global", id="*"),
        )
    assert shorter.value.message == "TOTAL_WINDOW_TOO_LONG"
    future = create_booking(b).result["reservation"]
    with sessions() as db:
        payload = db.scalar(
            select(ReservationEvent.payload).where(
                ReservationEvent.reservation_id == future["id"], ReservationEvent.version == 1
            )
        )
        limited = CreationEvidence.model_validate(payload).quota_admission
        assert (
            db.scalar(
                select(ReservationEvent.payload).where(
                    ReservationEvent.reservation_id == made["id"], ReservationEvent.version == 1
                )
            )
            == original
        )
    assert (
        limited.limit.gpu_seconds == 3600
        and limited.role_context.selected_role == "fixture-profile-editor"
    )
    assert limited.basis == "period_not_started"
    with sessions.begin() as db:
        primary = db.scalar(select(Role.id).where(Role.name == "fixture-profile-editor"))
        db.execute(
            delete(RoleBinding).where(
                RoleBinding.user_id == str(b.f.p.actor.actor_id), RoleBinding.role_id == primary
            )
        )
    with pytest.raises(DomainError) as base:
        create_booking(b, b.start + timedelta(minutes=20))
    assert base.value.code == "GPU_QUOTA_REACHED"


def test_group_booking_keeps_formal_quota_proof(publication, coverage):
    from aris.core.access.models import ExternalIdentity
    from aris.core.access.schemas import ExternalSubject
    from aris.core.commands.gateway_schemas import ExternalCommandActor
    from aris.interfaces.slack.direct_booking import DirectBookings, Review
    from aris.modules.nova.group_booking import GroupBookingCommand, GroupRequest
    from aris.modules.vega.target_schemas import GpuInventoryLabel

    b = booking_source(publication, coverage)
    owner = b.f.p.actor.actor_id
    subject = ExternalSubject(provider="slack", namespace="TGROUP", external_id="UTEST")
    actor = ExternalCommandActor(subject=subject, request_id="formal-group")
    with b.create.sessions.begin() as db:
        db.add(ExternalIdentity(id=str(uuid4()), user_id=str(owner), **subject.model_dump()))

    def label(db, q):
        return GpuInventoryLabel(gpu_uuid=b.gpu, node_id=b.node, index=0, model="Fixture")

    cmd = GroupBookingCommand(b.create, SimpleNamespace(label_in_transaction=label))
    adapter = DirectBookings(cmd, SecretStr("test-formal-group-12345678901234567890"))
    request = GroupRequest(
        gpu_uuids=(b.gpu,), start_at=b.start, duration_minutes=10, purpose="test"
    )
    review = Review(cmd.preview(actor, request), "UTC")
    assert not review.preview.unavailable
    assert "成功" in adapter.decide(actor, owner, uuid4(), review, True)
    with b.create.sessions() as db:
        payload = db.scalar(select(ReservationEvent.payload).where(ReservationEvent.version == 1))
        proof = CreationEvidence.model_validate(payload).quota_admission
        assert proof.basis == "period_not_started" and not proof.reservation_precharge
