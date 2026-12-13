from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from aris.core.audit import AuditEntry
from aris.modules.lyra.week_retention_work_schemas import RetentionStep, WeekRetentionRequest
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from tests.test_member_portal_api import login, perform, portal, post, window
from tests.test_member_portal_core import MEMBER_TOKEN, NOW, issue, members, register

__all__ = ["portal", "members"]
PLAN = uuid5(NAMESPACE_URL, "aris-fixture-retention-retry")
CONFIG = {
    "retention_retries": True,
    "retention_status": [
        {
            "source": {"agent_id": "agent-a", "node_id": "node-a"},
            "plan_ids": [str(PLAN)],
            "automatic_configured": True,
        }
    ],
}


def failed_work(manager, reason="DEPENDENCY_UNAVAILABLE", *, wrong_source=False):
    work = WeekRetentionWorkService(manager.sessions, (PLAN,), enabled=True, clock=lambda: NOW)
    request = WeekRetentionRequest(
        plan_id=PLAN,
        source={"agent_id": "agent-b", "node_id": "node-a"}
        if wrong_source
        else CONFIG["retention_status"][0]["source"],
        week=NOW.date() - timedelta(days=NOW.weekday()),
        definition_fingerprint="a" * 64,
        report_fingerprint="b" * 64,
    )
    work.register(request)
    work.run_once(
        lambda _: RetentionStep(state="ready", stage="proofs", detail={"proof_day_index": 7})
    )
    claim = work.claim()
    assert work.finish(
        claim, RetentionStep(state="failed", stage="payloads", reason=reason), failures=3
    )
    return work, work.exact(request.id)


def parameters(saved):
    return {
        "work_id": str(saved.request.id),
        "node_id": saved.request.source.node_id,
        "week": str(saved.request.week),
        "expected_updated_at": saved.updated_at.isoformat(),
        "expected_attempt": saved.attempts,
    }


def failed_command(client, components, body, key):
    response = post(
        client,
        "/internal/commands",
        {"command": "lyra.retry_week_retention", "parameters": body},
        key,
    )
    assert response.status_code == 202, response.text
    outcome = response.json()["outcome"]
    confirmed = post(
        client,
        "/internal/commands/" + outcome["command_id"] + "/confirm",
        {"proof": outcome["proof"]},
        key + "-confirm",
    )
    assert confirmed.status_code == 202
    result = components.worker.run_once()
    assert result.state == "failed"
    return result


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
def test_confirmed_cleanup_retry_preserves_progress_and_rejects_stale_attempt(portal):
    app, components, manager, admin = portal
    user = register(manager, admin)
    issue(manager, admin, user)
    work, failed = failed_work(manager)
    body = parameters(failed)
    with TestClient(app) as client:
        login(client, MEMBER_TOKEN)
        denied = post(
            client,
            "/internal/commands",
            {"command": "lyra.retry_week_retention", "parameters": body},
            "member-retry",
        )
        assert denied.status_code == 403 and work.exact(failed.request.id) == failed
        login(client)
        view = post(
            client,
            "/internal/members/general",
            {"node_id": "node-a", "window": window(), "include_retention": True},
        )
        assert view.json()["retention"]["jobs"][0]["can_retry"]
        assert view.json()["retention"]["jobs"][0]["attempts"] == failed.attempts
        result = perform(client, components, "lyra.retry_week_retention", body, "cleanup-retry")
        assert result["outcome"]["result"]["state"] == "ready"
        ready = work.exact(failed.request.id)
        assert ready.state == "ready" and ready.consecutive_failures == 0
        assert ready.attempts == failed.attempts and ready.detail == failed.detail
        assert ready.request == failed.request and work.next_due_at() == NOW
        repeat = post(
            client,
            "/internal/commands",
            {"command": "lyra.retry_week_retention", "parameters": body},
            "cleanup-retry",
        )
        assert repeat.status_code == 200 and repeat.json()["outcome"]["state"] == "succeeded"
        assert work.exact(failed.request.id) == ready
        # A second failure at the very same frozen timestamp must not allow the
        # old confirmation to reset a newer attempt.
        claim = work.claim()
        assert work.finish(
            claim,
            RetentionStep(state="failed", stage="payloads", reason="DEPENDENCY_UNAVAILABLE"),
            failures=3,
        )
        again = work.exact(failed.request.id)
        assert again.updated_at == failed.updated_at and again.attempts > failed.attempts
        stale = failed_command(client, components, body, "stale-retry")
        assert stale.code == "CONFLICT" and work.exact(failed.request.id) == again
    expected_audits = 1
    if manager.sessions.kw["bind"].dialect.name == "postgresql":
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from aris.core.commands.schemas import ActorContext
        from aris.core.contracts import DomainError
        from aris.modules.lyra.week_retention_work_schemas import RetryWeekRetention

        barrier = Barrier(2)
        fresh = RetryWeekRetention.model_validate(parameters(again))

        def retry():
            barrier.wait(timeout=5)
            try:
                with manager.sessions.begin() as db:
                    return work.retry_in_transaction(
                        db,
                        ActorContext(actor_id=admin, request_id="fixture-concurrent-retry"),
                        fresh,
                    ).state
            except DomainError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: retry(), range(2))) == ["CONFLICT", "ready"]
        expected_audits = 2
    with manager.sessions() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditEntry)
                .where(AuditEntry.action == "lyra.retention.retry_requested")
            )
            == expected_audits
        )


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
@pytest.mark.parametrize("wrong_source", [False, True])
def test_evidence_or_source_failure_cannot_be_retried_as_a_database_failure(portal, wrong_source):
    app, components, manager, _ = portal
    work, saved = failed_work(
        manager,
        "DEPENDENCY_UNAVAILABLE" if wrong_source else "WEEK_EVIDENCE_REVIEW_REQUIRED",
        wrong_source=wrong_source,
    )
    with TestClient(app) as client:
        login(client)
        view = post(
            client,
            "/internal/members/general",
            {"node_id": "node-a", "window": window(), "include_retention": True},
        )
        if wrong_source:
            assert view.json()["retention"]["state"] == "unavailable"
            assert view.json()["retention"]["jobs"] == []
        else:
            assert not view.json()["retention"]["jobs"][0]["can_retry"]
        assert (
            failed_command(client, components, parameters(saved), "fatal-retry").code == "CONFLICT"
        )
        assert work.exact(saved.request.id) == saved
    with manager.sessions() as db:
        assert not db.scalar(
            select(func.count())
            .select_from(AuditEntry)
            .where(AuditEntry.action == "lyra.retention.retry_requested")
        )


@pytest.mark.parametrize("portal", [CONFIG], indirect=True)
def test_postgresql_confirmed_retry_wakes_sleeping_cleanup_without_periodic_reads(portal):
    from threading import Event, Thread
    from time import sleep
    from types import SimpleNamespace

    from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
    from aris.apps.ops.weekly_retention import WeeklyRetentionRunner
    from aris.core.db_wakeup import DatabaseWorkListener

    app, components, manager, _ = portal
    engine = manager.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires real cross-connection work notification")
    work, failed = failed_work(manager)
    stop, connected, completed = Event(), Event(), Event()
    scans, errors = [], []

    class FixtureWorkflow:
        schedules = SimpleNamespace(clock=lambda: NOW)
        prepared_logs = SimpleNamespace(retry_notified=lambda: None)

        def __init__(self):
            self.work = work

        def discover(self):
            scans.append(True)
            return 0, False

        def __call__(self, request):
            assert request == failed.request
            # This transport fixture completes metadata only; it never retires
            # a packet or replaces the real domain safety checks.
            return RetentionStep(state="completed", stage="done")

    runner = WeeklyRetentionRunner(FixtureWorkflow(), max_steps=1)

    def metadata_only_drain(stopping=lambda: False):
        # This fixture exercises confirmed retry transport and the real persisted
        # work cursor. Domain cleanup phases have their own full-chain fixtures.
        runner.workflow.discover()
        tick = work.run_once(runner.workflow)
        return {
            "state": "weekly_retention_processed",
            "completed": int(tick.state == "completed"),
            "progressed_steps": int(tick.state in {"ready", "completed"}),
            "needs_attention": tick.state == "failed",
        }, work.next_due_at()

    runner.drain = metadata_only_drain
    runner.listener = DatabaseWorkListener(
        engine.url.render_as_string(hide_password=False),
        RETENTION_WAKE_CHANNEL,
        frozenset({str(PLAN)}),
        runner.notify,
    )

    def emit(value):
        if value["state"] == "database_work_listener_ready":
            connected.set()
        if value.get("completed") == 1:
            completed.set()

    def run():
        try:
            runner.run(stop.is_set, emit)
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=run)
    thread.start()
    try:
        assert connected.wait(5)
        sleep(0.6)
        before = len(scans)
        sleep(0.7)
        assert len(scans) == before
        with TestClient(app) as client:
            login(client)
            result = perform(
                client,
                components,
                "lyra.retry_week_retention",
                parameters(failed),
                "cross-process-retry",
            )
            assert result["outcome"]["result"]["state"] == "ready"
        assert completed.wait(4), errors
        assert work.exact(failed.request.id).state == "completed"
        assert len(scans) > before
        sleep(0.6)
        after = len(scans)
        sleep(0.7)
        assert len(scans) == after
    finally:
        stop.set()
        runner.notify()
        thread.join(timeout=3)
        assert not thread.is_alive() and not errors
