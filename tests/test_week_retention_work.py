from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from aris.core.contracts import DomainError
from aris.core.db import SCHEMA_REVISION
from aris.modules.lyra.retention_repo import RecordingRegistrationBusy
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow
from aris.modules.lyra.week_retention_work_schemas import RetentionStep, WeekRetentionRequest
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.vega.archive_guard_service import ArchiveSourceBusy
from tests.test_administration import NOW
from tests.test_trace_consumer import consumer as consumer


@pytest.fixture
def work(client):
    sessions = sessionmaker(client.app.state.engine, expire_on_commit=False)
    plan = uuid4()
    clock = [NOW]
    service = WeekRetentionWorkService(sessions, (plan,), enabled=True, clock=lambda: clock[0])
    request = WeekRetentionRequest(
        plan_id=plan,
        definition_fingerprint="1" * 64,
        source={"agent_id": "agent-a", "node_id": "node-a"},
        week=NOW.date(),
        report_fingerprint="2" * 64,
    )
    return service, request, clock


def test_retention_work_registers_once_and_scopes_queries_and_claims(work):
    service, request, _ = work
    first = service.register(request)
    assert service.register(request) == first
    assert service.latest_week(request.plan_id) == request.week
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(WeekRetentionWorkRow)) == 1
    foreign = WeekRetentionWorkService(service.sessions, (uuid4(),), enabled=True)
    assert foreign.claim() is None and foreign.next_due_at() is None
    assert foreign.recent() == ()
    assert service.recent() == (first,)
    with pytest.raises(ValueError):
        service.recent(limit=9)
    with pytest.raises(DomainError) as hidden:
        foreign.exact(request.id)
    assert hidden.value.code == "NOT_FOUND"
    with pytest.raises(DomainError) as refused:
        service.register(request.model_copy(update={"report_fingerprint": "3" * 64}))
    assert refused.value.code == "CONFLICT"
    assert service.exact(request.id) == first


def test_retention_work_steps_wait_only_until_their_deadline_and_stop_when_done(work):
    service, request, clock = work
    service.register(request)
    calls = []

    def wait_for_source(incoming):
        calls.append(incoming)
        return RetentionStep(
            state="waiting",
            stage="payloads",
            reason="WAITING_SOURCE_PROGRESS",
            next_due_at=clock[0] + timedelta(seconds=60),
        )

    waiting = service.run_once(wait_for_source)
    assert waiting.state == "waiting" and calls == [request]
    assert service.run_once(wait_for_source).state == "idle"
    assert calls == [request]
    clock[0] += timedelta(seconds=60)
    assert (
        service.run_once(lambda _: RetentionStep(state="completed", stage="done")).state
        == "completed"
    )
    assert service.next_due_at() is None
    assert service.run_once(wait_for_source).state == "idle"
    assert calls == [request]
    assert service.exact(request.id).attempts == 2


def test_retention_work_recovers_expired_claim_and_rejects_old_completion(work):
    service, request, clock = work
    service.register(request)
    original = service.claim()
    assert original is not None and service.claim() is None
    clock[0] = original.expires_at + timedelta(microseconds=1)
    recovered = service.claim()
    assert recovered is not None and recovered.attempt == original.attempt + 1
    assert recovered.request == original.request and recovered.lease_token != original.lease_token
    outcome = RetentionStep(state="completed", stage="done")
    assert service.finish(original, outcome) is False
    assert service.finish(recovered.model_copy(update={"attempt": 99}), outcome) is False
    assert service.finish(recovered, outcome) is True
    assert service.finish(recovered, outcome) is False
    assert service.next_due_at() is None


def test_retention_work_transient_errors_have_finite_retries_and_pause(work):
    service, request, clock = work
    service.register(request)
    committed = {"proof_day_index": 7, "action": "checked_completed_day"}
    assert (
        service.run_once(
            lambda _: RetentionStep(state="ready", stage="proofs", detail=committed)
        ).state
        == "ready"
    )

    def unavailable(_):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture temporary failure", 503)

    for attempt in range(1, 4):
        result = service.run_once(unavailable)
        assert result.state == ("waiting" if attempt < 3 else "failed")
        current = service.exact(request.id)
        assert current.consecutive_failures == attempt and current.attempts == attempt + 1
        assert current.detail == committed and current.stage == "proofs"
        assert result.detail == {}  # Failed attempts must not recount earlier work.
        clock[0] += timedelta(seconds=60)
    assert service.next_due_at() is None
    assert service.run_once(unavailable).state == "idle"
    with service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(WeekRetentionWorkRow)) == 1


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (RecordingRegistrationBusy, "WAITING_RECORDING_REGISTRATION"),
        (ArchiveSourceBusy, "WAITING_SOURCE_READERS"),
    ],
)
def test_recording_registration_yields_without_losing_progress_or_using_failure_budget(
    work, kind, reason
):
    service, request, clock = work
    service.register(request)
    committed = {"proof_day_index": 7, "action": "compacted_receipts", "through_seq": 128}
    service.run_once(lambda _: RetentionStep(state="ready", stage="payloads", detail=committed))

    def busy(_):
        raise kind()

    def unavailable(_):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Fixture database failure", 503)

    assert service.run_once(unavailable).state == "waiting"
    clock[0] += timedelta(seconds=60)
    for _ in range(4):
        tick = service.run_once(busy)
        assert tick.state == "waiting" and tick.reason == reason
        assert tick.next_due_at == clock[0] + timedelta(seconds=5)
        saved = service.exact(request.id)
        assert saved.consecutive_failures == 1 and saved.detail == committed
        assert tick.detail == {} and saved.stage == "payloads"
        assert service.run_once(busy).state == "idle"
        clock[0] += timedelta(seconds=60)
    assert service.run_once(unavailable).state == "waiting"
    clock[0] += timedelta(seconds=60)
    assert service.run_once(unavailable).state == "failed"
    assert service.exact(request.id).consecutive_failures == 3


def test_retention_work_paused_or_interrupted_worker_does_not_claim_fake_success(work):
    service, request, _ = work
    paused = WeekRetentionWorkService(service.sessions, service.plan_ids, enabled=False)
    with pytest.raises(DomainError) as refused:
        paused.register(request)
    assert refused.value.code == "RETENTION_NOT_CONFIGURED"
    service.register(request)

    def stopped(_):
        raise SystemExit("Fixture process stopped after claiming")

    with pytest.raises(SystemExit):
        service.run_once(stopped)
    stored = service.exact(request.id)
    assert stored.state == "running" and stored.stage != "done"
    assert service.next_due_at() == stored.lease_expires_at


def test_retention_work_input_and_completed_results_are_immutable(work):
    service, request, _ = work
    service.register(request)
    with pytest.raises(IntegrityError), service.sessions.begin() as db:
        db.execute(update(WeekRetentionWorkRow).values(fingerprint="9" * 64))
    assert (
        service.run_once(lambda _: RetentionStep(state="completed", stage="done")).state
        == "completed"
    )
    with pytest.raises(IntegrityError), service.sessions.begin() as db:
        db.execute(update(WeekRetentionWorkRow).values(attempts=99))
    assert service.exact(request.id).attempts == 1


def test_retention_work_migration_refuses_to_discard_nonempty_progress(work):
    service, request, _ = work
    service.register(request)
    with pytest.raises(RuntimeError, match="Cannot discard durable retention work"):
        command.downgrade(Config("alembic.ini"), "0055")
    with service.sessions() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_REVISION
    assert service.exact(request.id).request == request


def test_postgresql_retention_work_has_one_claim_winner(work):
    service, request, _ = work
    if service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires independent PostgreSQL row-locking connections")
    service.register(request)
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return service.claim()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: claim(), range(2)))
    assert sum(claim is not None for claim in claims) == 1
    assert service.exact(request.id).attempts == 1


def test_finished_source_wakes_only_its_next_waiting_week(work):
    initial, original, clock = work
    next_plan, foreign_plan, held_plan = uuid4(), uuid4(), uuid4()
    service = WeekRetentionWorkService(
        initial.sessions,
        (original.plan_id, next_plan, foreign_plan, held_plan),
        enabled=True,
        clock=initial.clock,
    )
    following = original.model_copy(
        update={"plan_id": next_plan, "week": original.week + timedelta(weeks=1)}
    )
    foreign = following.model_copy(
        update={
            "plan_id": foreign_plan,
            "source": original.source.model_copy(
                update={"node_id": "node-b", "agent_id": "agent-b"}
            ),
        }
    )
    held = following.model_copy(update={"plan_id": held_plan})
    later = following.model_copy(update={"week": following.week + timedelta(weeks=1)})
    due = clock[0] + timedelta(days=3)
    for req in (following, foreign, held, later):
        service.register(req)
        waiting = service.claim()
        assert waiting is not None and waiting.request == req
        assert service.finish(
            waiting,
            RetentionStep(
                state="waiting",
                stage="payloads",
                next_due_at=due,
                reason="WAITING_SUCCESSOR_CONTEXT" if req == held else "WAITING_EARLIER_WEEK",
                detail={"proof_day_index": 7},
            ),
        )
    before = service.exact(following.id)
    service.register(original)
    claim = service.claim()
    assert claim is not None and claim.request == original
    assert service.finish(
        claim, RetentionStep(state="ready", stage="payloads", detail={"action": "retired_payloads"})
    )
    assert service.exact(following.id) == before
    # A lost lease cannot release a later week, even with a valid-looking result.
    completed = RetentionStep(
        state="completed",
        stage="done",
        detail={"action": "verified_week_payloads_and_receipts_complete"},
    )
    assert not service.finish(claim, completed)
    next_claim = service.claim()
    assert next_claim is not None and next_claim.request == original
    assert service.finish(next_claim, completed)
    assert service.exact(following.id) == before.model_copy(update={"available_at": clock[0]})
    for req in (foreign, held, later):
        assert service.exact(req.id).available_at == due
    assert service.claim().request == following


def test_waiting_result_rechecks_the_original_archive_cursor(work, consumer):
    from aris.modules.vega.payload_retirement_service import VegaPayloadMaintenance
    from tests.test_payload_retirement import MAINTENANCE, prepare
    from tests.test_trace_consumer import seed

    service, request, clock = work
    seed(consumer)
    service.register(request)
    claim = service.claim()
    assert claim is not None
    due = clock[0] + timedelta(days=2)
    wait = RetentionStep(
        state="waiting",
        stage="payloads",
        reason="WAITING_EARLIER_WEEK",
        next_due_at=due,
        detail={"earlier_week_seq": 2, "proof_day_index": 7},
    )
    assert service.finish(claim, wait)
    assert service.next_due_at() == due
    clock[0] = due
    claim = service.claim()
    assert claim is not None
    # While a successor holds its lease, an independent retirement commits
    # the exact packet seen by its earlier preview. The old waiting result
    # must not park it for days after that commit.
    retired = VegaPayloadMaintenance(consumer.sessions).retire(MAINTENANCE, prepare(consumer))
    assert retired.through_seq == 2
    assert service.finish(claim, wait.model_copy(update={"next_due_at": due + timedelta(days=2)}))
    assert service.next_due_at() == clock[0]
    claim = service.claim()
    assert claim is not None and claim.request == request
    still_blocked = wait.model_copy(
        update={"next_due_at": due + timedelta(days=2), "detail": {"earlier_week_seq": 3}}
    )
    assert service.finish(claim, still_blocked)
    assert service.next_due_at() == still_blocked.next_due_at


def test_committed_review_change_wakes_only_exact_week_and_matching_wait(work):
    service, request, clock = work
    service.register(request)
    wait = RetentionStep(
        state="waiting",
        stage="payloads",
        reason="WAITING_SOURCE_PROGRESS",
        next_due_at=clock[0] + timedelta(days=1),
        detail={"blockers": ["selected_day_ledger_changed"], "proof_day_index": 7},
    )
    service.run_once(lambda _: wait)
    initial = service.exact(request.id)
    with service.sessions() as db:
        assert service.review_source_changed_in_transaction(db, request, "selection")
        db.rollback()
    assert service.exact(request.id) == initial
    with service.sessions.begin() as db:
        for changes in (
            {"week": request.week + timedelta(weeks=1)},
            {"source": request.source.model_copy(update={"node_id": "node-b"})},
            {"definition_fingerprint": "b" * 64},
            {"report_fingerprint": "b" * 64},
        ):
            assert not service.review_source_changed_in_transaction(
                db, request.model_copy(update=changes), "selection"
            )
        assert not service.review_source_changed_in_transaction(db, request, "seal")
        assert service.review_source_changed_in_transaction(db, request, "selection")
        assert not service.review_source_changed_in_transaction(db, request, "selection")
    due = service.exact(request.id)
    assert due.available_at == clock[0] and due.detail == initial.detail
    assert due.attempts == initial.attempts
    failed = RetentionStep(state="failed", stage="payloads", reason="DEPENDENCY_UNAVAILABLE")
    service.run_once(lambda _: failed)
    with service.sessions.begin() as db:
        assert not service.review_source_changed_in_transaction(db, request, "selection")
    assert service.exact(request.id).state == "failed"


def test_review_commit_during_read_is_visible_when_this_lease_finishes(work):
    service, request, clock = work
    service.register(request)
    claim = service.claim()
    assert claim is not None
    wait = RetentionStep(
        state="waiting",
        stage="payloads",
        reason="WAITING_SHARED_SOURCE_SEAL",
        next_due_at=clock[0] + timedelta(days=1),
    )
    with service.sessions.begin() as db:
        assert service.review_source_changed_in_transaction(db, request, "seal")
    assert service.finish(claim, wait)
    current = service.exact(request.id)
    assert current.available_at == clock[0] and current.detail == {}
    next_claim = service.claim()
    assert next_claim
    # A review from the previous lease cannot repeatedly wake this one. A
    # writer without the hook is picked up at the persisted daily deadline.
    assert service.finish(next_claim, wait)
    assert service.claim() is None
    clock[0] += timedelta(days=1)
    fresh = WeekRetentionWorkService(
        service.sessions, (request.plan_id,), enabled=True, clock=lambda: clock[0]
    )
    assert fresh.claim() is not None


def test_native_review_commit_while_planner_finishes_keeps_exact_wait_due(work):
    from threading import Event

    from sqlalchemy import event

    service, req, clock = work
    engine = service.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL concurrent row update")
    service.register(req)
    claim = service.claim()
    assert claim
    looking = Event()

    def observe(conn, cursor, statement, parameters, context, executemany):
        if "FROM usage_week_retention_work" in statement:
            looking.set()

    wait = RetentionStep(
        state="waiting",
        stage="details",
        reason="WAITING_SHARED_WEEK_REVIEW",
        next_due_at=clock[0] + timedelta(days=1),
    )
    with ThreadPoolExecutor(max_workers=1) as executor, service.sessions() as writer:
        assert service.review_source_changed_in_transaction(writer, req, "shared_review")
        writer.flush()
        event.listen(engine, "before_cursor_execute", observe)
        try:
            finishing = executor.submit(service.finish, claim, wait)
            assert looking.wait(3)
            writer.commit()
            assert finishing.result(timeout=4)
        finally:
            writer.rollback()
            event.remove(engine, "before_cursor_execute", observe)
    assert service.exact(req.id).available_at == clock[0]
