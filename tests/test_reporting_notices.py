from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, func, select, update

from aris.core.access.models import (
    ExternalIdentity,
    Permission,
    Role,
    RoleBinding,
    RolePermission,
    User,
)
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.service import NotificationService
from aris.modules.lyra.reporting_gap_history_repo import ReportingGapHistoryRepository
from aris.modules.lyra.reporting_gap_history_service import ReportingGapHistoryService
from aris.modules.lyra.reporting_notice_service import ReportingNoticeService
from aris.modules.lyra.reporting_notice_template import ReportingNoticeTemplate
from aris.modules.vega.models import AgentMessage
from tests.test_activity_preview_service import SOURCE, preview_source
from tests.test_administration import NAMESPACE, admin_state
from tests.test_heartbeat import beat, heartbeat
from tests.test_mapping_history import history_state
from tests.test_notifications import LIMITS, FixtureTransport
from tests.test_recorded_usage import readings
from tests.test_usage_derivations import derivations
from tests.test_usage_ledger import ledger

__all__ = ["preview_source", "admin_state", "history_state", "derivations", "ledger", "readings"]


@pytest.fixture
def notice_state(preview_source):
    preview, source, actor, readings = preview_source
    sessions = source.sessions
    other = UUID(str(readings[1][2]))
    with sessions.begin() as db:
        role = str(uuid4())
        db.add(Role(id=role, name="fixture-reception-" + role))
        permissions = []
        for name in ("identity.manage", "usage.read_all", "usage.read_general"):
            value = db.scalar(select(Permission.id).where(Permission.name == name))
            if value is None:
                value = str(uuid4())
                db.add(Permission(id=value, name=name))
            permissions.append(value)
        db.flush()
        db.add_all([RolePermission(role_id=role, permission_id=id) for id in permissions])
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(actor.actor_id),
                role_id=role,
                scope_type="global",
                scope_id="*",
            )
        )
        general = str(uuid4())
        db.add(Role(id=general, name="fixture-reception-member-" + general))
        db.flush()
        db.add(RolePermission(role_id=general, permission_id=permissions[-1]))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(other),
                role_id=general,
                scope_type="node",
                scope_id="node-a",
            )
        )
    history = ReportingGapHistoryService(preview)
    assert history.scan_next(actor, SOURCE, first_seq=3).state == "caught_up"
    with sessions() as db:
        position = ReportingGapHistoryRepository(db).position(SOURCE)
    now = {"at": position.last_report.received_at + timedelta(seconds=179)}
    history.clock = lambda: now["at"]
    source.clock = lambda: now["at"] + timedelta(seconds=1)
    notifications = NotificationService(
        sessions,
        NAMESPACE,
        [ReportingNoticeTemplate()],
        clock=lambda: now["at"],
        recipient_user_ids=frozenset((actor.actor_id, other)),
    )
    service = ReportingNoticeService(
        history,
        notifications,
        operator_id=actor.actor_id,
        sources=(SOURCE,),
        automatic_after=position.last_report.received_at + timedelta(seconds=1),
    )
    transport = FixtureTransport(sessions)
    dispatcher = NotificationDispatcher(notifications, LIMITS, transport)
    return service, history, actor, now, readings, dispatcher, transport, other, role


def counts(state):
    with state[0].sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(model))
            for model in (DomainEvent, NotificationOutbox)
        )


def interrupt(state):
    service, history, actor, now, *_ = state
    now["at"] += timedelta(seconds=1)
    assert history.scan_next(
        actor, SOURCE, first_seq=3, detect_received_silence=True
    ).received_silence
    return service.capture(SOURCE)


def recover(state):
    service, history, actor, now, readings, *_ = state
    now["at"] += timedelta(seconds=30)
    assert beat(readings[0][4], heartbeat(seq=8)).status_code == 200
    with service.sessions.begin() as db:
        db.execute(update(AgentMessage).where(AgentMessage.seq == 8).values(received_at=now["at"]))
    assert history.scan_next(actor, SOURCE, first_seq=3, detect_received_silence=True).saved == 1
    return service.capture(SOURCE)


def test_reception_notices_are_quiet_healthy_then_send_once_and_recover_to_delivered_recipients(
    notice_state,
):
    service, _, _, _, _, dispatcher, transport, *_ = notice_state
    before = counts(notice_state)
    engine = service.sessions.kw["bind"]

    def no_write(conn, cursor, statement, *_):
        assert statement.lstrip().split(None, 1)[0].upper() not in {"INSERT", "UPDATE", "DELETE"}

    event.listen(engine, "before_cursor_execute", no_write)
    try:
        assert service.capture(SOURCE) == ()
    finally:
        event.remove(engine, "before_cursor_execute", no_write)
    pending = interrupt(notice_state)
    assert len(pending) == 2 and all(not h.duplicate for h in pending)
    assert counts(notice_state) == (before[0] + 1, before[1] + 2)
    again = service.capture(SOURCE)
    assert all(h.duplicate for h in again)
    for _ in range(2):
        assert dispatcher.run_once().state == "delivered"
    assert dispatcher.run_once() is None and len(transport.sent) == 2
    assert all("cause is unknown" in p.content.summary for p in transport.sent)
    recovery = recover(notice_state)
    assert len(recovery) == 2
    assert all(h.duplicate for h in service.capture(SOURCE))
    for _ in range(2):
        assert dispatcher.run_once().state == "delivered"
    assert dispatcher.run_once() is None and len(transport.sent) == 4
    assert all(p.content.title == "ARIS reports resumed" for p in transport.sent[2:])


def test_recovered_before_delivery_suppresses_stale_interruption_and_unsent_recovery(notice_state):
    *_, dispatcher, transport, _other, _role = notice_state
    assert len(interrupt(notice_state)) == 2
    assert recover(notice_state) == ()
    for _ in range(2):
        result = dispatcher.run_once()
        assert result.state == "failed" and result.code == "RECEPTION_ALREADY_CHANGED"
    assert not transport.sent and dispatcher.run_once() is None
    assert notice_state[0].capture(SOURCE) == ()


def test_reporting_notice_transaction_rolls_back_event_and_all_recipients(
    notice_state, monkeypatch
):
    service, history, actor, now, *_ = notice_state
    now["at"] += timedelta(seconds=1)
    history.scan_next(actor, SOURCE, first_seq=3, detect_received_silence=True)
    before = counts(notice_state)
    original = service.notifications.enqueue
    attempts = []

    def fail(db, intent):
        result = original(db, intent)
        attempts.append(result)
        if len(attempts) == 2:
            raise RuntimeError("fixture notice capture failure")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(service.notifications, "enqueue", fail)
        with pytest.raises(RuntimeError, match="capture failure"):
            service.capture(SOURCE)
    assert counts(notice_state) == before
    assert len(service.capture(SOURCE)) == 2


@pytest.mark.parametrize("recipient_change", ["suspend", "identity_binding"])
def test_recipient_revocation_isolated_and_operator_revocation_blocks_delivery(
    notice_state, recipient_change
):
    service, _, _, _, _, dispatcher, transport, other, role = notice_state
    assert len(interrupt(notice_state)) == 2
    with service.sessions.begin() as db:
        if recipient_change == "suspend":
            db.execute(update(User).where(User.id == str(other)).values(status="suspended"))
        else:
            db.execute(
                update(ExternalIdentity)
                .where(ExternalIdentity.user_id == str(other))
                .values(external_id="URECEPTIONCHANGED")
            )
    results = [dispatcher.run_once() for _ in range(2)]
    assert sorted(r.state for r in results) == ["delivered", "failed"] and len(transport.sent) == 1
    assert len(recover(notice_state)) == 1
    with service.sessions.begin() as db:
        permission = db.scalar(select(Permission.id).where(Permission.name == "identity.manage"))
        db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == role, RolePermission.permission_id == permission
            )
        )
    assert dispatcher.run_once().state == "failed" and len(transport.sent) == 1
    with pytest.raises(DomainError, match="not granted"):
        service.capture(SOURCE)


def test_reception_delivery_test_is_explicit_scoped_and_never_changes_health_facts(notice_state):
    service, _, _, _, _, dispatcher, transport, other, *_ = notice_state
    with service.sessions() as db:
        before = ReportingGapHistoryRepository(db).position(SOURCE)
    id = uuid4()
    first = service.delivery_test(SOURCE, id)
    assert len(first) == 2
    assert all(h.duplicate for h in service.delivery_test(SOURCE, id))
    for _ in range(2):
        assert dispatcher.run_once().state == "delivered"
    assert all("No outage is being reported" in item.content.summary for item in transport.sent)
    with service.sessions() as db:
        assert ReportingGapHistoryRepository(db).position(SOURCE) == before
        with pytest.raises(DomainError):
            service.notifications.delivered_in_transaction(db, uuid4(), uuid4())
    with pytest.raises(DomainError):
        service.delivery_test(SOURCE.model_copy(update={"node_id": "node-b"}), uuid4())


def test_postgresql_concurrent_reporting_capture_has_one_event_and_one_notice_per_recipient(
    notice_state, database_url
):
    if not database_url.startswith("postgresql"):
        pytest.skip("requires native notification uniqueness")
    service, history, actor, now, *_ = notice_state
    now["at"] += timedelta(seconds=1)
    history.scan_next(actor, SOURCE, first_seq=3, detect_received_silence=True)
    before = counts(notice_state)

    def capture(_):
        for attempt in range(3):
            try:
                return service.capture(SOURCE)
            except DomainError as error:
                if error.code != "RETRYABLE_DATABASE_ERROR" or attempt == 2:
                    raise
        raise AssertionError("unreachable")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(capture, range(2)))
    assert {h.notification_id for h in results[0]} == {h.notification_id for h in results[1]}
    assert counts(notice_state) == (before[0] + 1, before[1] + 2)


def test_reception_runner_sleeps_after_success_and_only_retries_known_pending_delivery(
    notice_state, monkeypatch
):
    from aris.apps.composition.reporting_notices import ReportingNoticeRunner
    from aris.core.notifications.schemas import NotificationDeliveryError

    service, history, actor, now, _, dispatcher, transport, *_ = notice_state
    runner = ReportingNoticeRunner(service, dispatcher)
    status = history.scan_next(actor, SOURCE, first_seq=3, detect_received_silence=True)
    assert runner.capture(status) == 0 and runner.dispatch_due() is None

    def unexpected(*args, **kwargs):
        pytest.fail("Idle notification runner reopened the queue")

    with monkeypatch.context() as patch:
        patch.setattr(service, "capture", unexpected)
        patch.setattr(dispatcher, "run_once", unexpected)
        patch.setattr(dispatcher, "next_due_at", unexpected)
        assert runner.capture(status) == 0 and runner.dispatch_due() is None
    now["at"] += timedelta(seconds=1)
    status = history.scan_next(actor, SOURCE, first_seq=3, detect_received_silence=True)
    assert runner.capture(status) == 2
    transport.error = NotificationDeliveryError(
        "SLACK_RATE_LIMITED", retryable=True, retry_after=60
    )
    assert runner.dispatch_due()["retry"] == 2
    assert runner.next_due_at == now["at"] + timedelta(seconds=60)
    now["at"] += timedelta(seconds=59)
    with monkeypatch.context() as patch:
        patch.setattr(dispatcher, "run_once", unexpected)
        patch.setattr(dispatcher, "next_due_at", unexpected)
        assert runner.capture(status) == 0 and runner.dispatch_due() is None
    now["at"] += timedelta(seconds=1)
    transport.error = None
    assert runner.dispatch_due()["delivered"] == 2
    assert runner.next_due_at is None
    now["at"] += timedelta(days=1)
    with monkeypatch.context() as patch:
        patch.setattr(dispatcher, "run_once", unexpected)
        patch.setattr(dispatcher, "next_due_at", unexpected)
        assert runner.dispatch_due() is None


def test_existing_health_worker_captures_and_delivers_notices_before_normal_stop(
    notice_state, monkeypatch, capsys
):
    import json
    import signal

    from aris.apps.composition.reporting_notices import ReportingNoticeRunner
    from aris.apps.ops import reporting_gap_history as ops

    service, history, actor, now, _, dispatcher, transport, *_ = notice_state
    runner = ReportingNoticeRunner(service, dispatcher)
    now["at"] += timedelta(seconds=1)
    config = ops.GapHistoryWorkerConfig(
        environment="test",
        database_url="sqlite+pysqlite:///not-opened-by-this-loop",
        actor_id=actor.actor_id,
        enabled=True,
        detect_report_silence=True,
        sources=(ops.ReportingScanBinding(source=SOURCE, first_seq=3),),
    )
    handlers = {}
    monkeypatch.setattr(
        ops.signal, "signal", lambda number, callback: handlers.setdefault(number, callback)
    )
    monkeypatch.setattr(ops, "sleep", lambda _: handlers[signal.SIGTERM](signal.SIGTERM, None))
    ops._run_scans(history, actor, config, 128, notices=runner)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(
        row.get("component") == "reception_notice" and row.get("queued") == 2 for row in rows
    )
    assert any(row.get("delivered") == 2 for row in rows)
    assert len(transport.sent) == 2 and runner.next_due_at is None
