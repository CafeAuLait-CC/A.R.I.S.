from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.service import NotificationService
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.usage_digest_schemas import EnqueueWeeklyDigest, WeeklyDigestSelection
from aris.modules.nova.usage_digest_service import WeeklyDigestService, WeeklyDigestTemplate
from tests.test_administration import NAMESPACE
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_weekly_coverage_schedule import (
    admin_state,
    derivations,
    drain,
    history_state,
    ledger,
    partition_recording,
    run_tick,
    setup,
)

__all__ = ["admin_state", "derivations", "history_state", "ledger", "partition_recording"]


@pytest.fixture(params=("window", "daily_rollups"))
def digest_state(partition_recording, settings, request):
    schedules, config, definition, clock, _ = setup(partition_recording, settings)
    if request.param == "window":
        id = UUID(drain(schedules, config)["snapshot_id"])
    else:
        definition = definition.model_copy(update={"daily_rollups": True})
        config = config.model_copy(update={"plans": (definition,)})
        for _ in range(64):
            value = run_tick(config, schedules, clock=schedules.clock)
            assert not value["needs_attention"]
            if value["plans"][0]["state"] == "daily_report_saved":
                id = UUID(value["plans"][0]["result"]["id"])
                break
        else:
            pytest.fail("Saved daily week not available")
    operator = ActorContext(actor_id=definition.calendar.owner_id, request_id="fixture-digest")
    member = UUID(str(partition_recording[2][2][2][4][1]))
    sessions = schedules.sessions
    with sessions.begin() as db:
        admin = str(partition_recording[2][2][2][3])
        admin_role = db.scalar(
            select(RoleBinding.role_id).where(
                RoleBinding.user_id == admin, RoleBinding.scope_type == "global"
            )
        )
        assert admin_role is not None
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(operator.actor_id),
                role_id=admin_role,
                scope_type="global",
                scope_id="*",
            )
        )
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_own"))
        role = str(uuid4())
        db.add(Role(id=role, name="fixture-digest-member-" + role))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(member),
                role_id=role,
                scope_type="node",
                scope_id="node-a",
            )
        )
    notifications = NotificationService(
        sessions,
        NAMESPACE,
        [WeeklyDigestTemplate()],
        clock=schedules.clock,
        recipient_user_ids=frozenset((operator.actor_id, member)),
    )
    service = WeeklyDigestService(
        notifications,
        UsageWindowReader(sessions, personal_node_projection=True, clock=schedules.clock),
        CoverageScheduleReader(
            sessions, (definition.id,), include_node_for_personal=True, clock=schedules.clock
        ),
    )
    selection = WeeklyDigestSelection(
        source=request.param,
        id=id,
        node_id="node-a",
        week=definition.calendar.first_week,
        timezone="UTC",
        recipient_user_id=member,
    )
    return service, operator, selection, sessions, clock


def counts(sessions):
    with sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(model))
            for model in (DomainEvent, OutboxEntry, NotificationOutbox)
        )


def reviewed(state):
    service, operator, selection, *_ = state
    summary = service.preview(operator, selection)
    return EnqueueWeeklyDigest(
        selection=selection, expected_summary_fingerprint=summary.fingerprint
    )


def test_saved_digest_personal_projection_delivery_and_repeat_do_not_expose_others(digest_state):
    service, operator, selection, sessions, _ = digest_state
    before = counts(sessions)
    member = service.preview(operator, selection)
    assert member.verified_usage_microseconds == 0
    owner = service.preview(
        operator, selection.model_copy(update={"recipient_user_id": operator.actor_id})
    )
    assert owner.verified_usage_microseconds > member.verified_usage_microseconds
    assert member.sampling_coverage == owner.sampling_coverage
    assert member.sampling_coverage is not None
    content = WeeklyDigestTemplate().render(member.model_dump(mode="json"))
    assert content.title == "Your weekly GPU usage"
    assert "0.000 GPU h" in content.fallback() and "confirmed subtotal" in content.fallback()
    assert "Total GPU use" not in content.fallback()
    assert str(operator.actor_id) not in content.fallback() and "GPU-a" not in content.fallback()
    assert counts(sessions) == before
    pending = reviewed(digest_state)
    first = service.enqueue(operator, pending)
    assert not first.duplicate
    assert counts(sessions) == tuple(n + delta for n, delta in zip(before, (1, 0, 1), strict=True))
    replay = service.enqueue(operator, pending)
    assert replay.duplicate and replay.notification_id == first.notification_id
    transport = FixtureTransport(sessions)
    dispatch = NotificationDispatcher(service.notifications, LIMITS, transport)
    assert dispatch.run_once().state == "delivered" and dispatch.run_once() is None
    assert len(transport.sent) == 1 and transport.sent[0].content == content
    assert service.enqueue(operator, pending).state == "delivered"
    assert dispatch.run_once() is None and len(transport.sent) == 1


def test_saved_digest_refusal_and_enqueue_failure_leave_no_request_or_message(
    digest_state, monkeypatch
):
    service, operator, selection, sessions, _ = digest_state
    pending = reviewed(digest_state)
    before = counts(sessions)
    with pytest.raises(DomainError) as mismatch:
        service.enqueue(
            operator, pending.model_copy(update={"expected_summary_fingerprint": "0" * 64})
        )
    assert mismatch.value.code == "CONFLICT" and counts(sessions) == before
    with pytest.raises(DomainError) as restricted:
        service.preview(operator, selection.model_copy(update={"recipient_user_id": uuid4()}))
    assert restricted.value.code == "PERMISSION_DENIED"
    with pytest.raises(DomainError):
        service.preview(
            ActorContext(actor_id=selection.recipient_user_id, request_id="fixture-member"),
            selection,
        )
    with pytest.raises(DomainError):
        service.preview(operator, selection.model_copy(update={"mode": "node"}))
    assert counts(sessions) == before
    original = service.notifications.enqueue

    def fail(db, intent):
        original(db, intent)
        raise RuntimeError("fixture digest enqueue interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(service.notifications, "enqueue", fail)
        with pytest.raises(RuntimeError, match="enqueue interrupted"):
            service.enqueue(operator, pending)
    assert counts(sessions) == before

    def revoke_after_enqueue(db, intent):
        value = original(db, intent)
        db.execute(
            delete(RoleBinding).where(RoleBinding.user_id == str(selection.recipient_user_id))
        )
        return value

    with monkeypatch.context() as patch:
        patch.setattr(service.notifications, "enqueue", revoke_after_enqueue)
        with pytest.raises(DomainError) as final_check:
            service.enqueue(operator, pending)
        assert final_check.value.code == "PERMISSION_DENIED"
    assert counts(sessions) == before
    with sessions.begin() as db:
        db.execute(
            delete(RoleBinding).where(RoleBinding.user_id == str(selection.recipient_user_id))
        )
    with pytest.raises(DomainError) as denied:
        service.enqueue(operator, pending)
    assert denied.value.code == "PERMISSION_DENIED" and counts(sessions) == before


def test_postgresql_duplicate_saved_digest_is_one_atomic_delivery_request(digest_state):
    service, operator, _, sessions, _ = digest_state
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL cross-transaction digest locking")
    pending = reviewed(digest_state)
    before = counts(sessions)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: service.enqueue(operator, pending), range(2)))
    assert sorted(result.duplicate for result in results) == [False, True]
    assert len({result.notification_id for result in results}) == 1
    assert counts(sessions) == tuple(n + delta for n, delta in zip(before, (1, 0, 1), strict=True))


def test_delivery_cli_paused_mode_never_connects_or_sends(tmp_path, monkeypatch, capsys):
    import json

    import aris.apps.ops.weekly_digest as operator

    path = tmp_path / "delivery.json"
    values = {
        "enabled": False,
        "database_url": "sqlite+pysqlite:///" + str(tmp_path / "not-created.db"),
        "namespace": NAMESPACE.model_dump(mode="json"),
        "operator_user_id": str(uuid4()),
        "node_ids": ["node-a"],
        "recipient_user_ids": [str(uuid4())],
        "notification_limits": LIMITS.model_dump(mode="json"),
    }
    path.write_text(json.dumps(values))
    path.chmod(0o600)

    def forbidden(*args, **kwargs):
        raise AssertionError("Paused delivery connected to a database")

    monkeypatch.setattr(operator, "build_engine", forbidden)
    for action in ("--validate", "--send-once", "--process-events-once"):
        assert operator.main(["--config", str(path), action]) == 0
    assert not (tmp_path / "not-created.db").exists()
    output = capsys.readouterr()
    assert '"notification_delivery": false' in output.out and not output.err
