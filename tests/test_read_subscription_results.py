"""Saved own results are bounded reads with current authority and no execution side effects."""

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from aris.core.access.admin_schemas import AdministrationBatch, BindRole
from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.core.notifications.schemas import NotificationDeliveryError
from aris.core.scheduler.models import ScheduledJobRow
from aris.intelligence.functional import FunctionalReadRuntime, bind_read_tool
from aris.interfaces.members.general_hardware import GeneralNode
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.plugins.registry_schemas import ChangeReadWorkflowState, SaveReadWorkflow
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_repo import ReadSubscriptionRepository
from aris.plugins.subscription_schemas import SubscriptionResultsQuery
from tests.test_member_portal_api import login, post
from tests.test_read_subscriptions import (
    CONTEXT,
    NodeInput,
    actor,
    context_admin,
    count,
    create,
    due,
    members,
    reminders,
    stop,
    subscriptions,
)
from tests.test_workflow_registry import context

__all__ = ["members", "reminders", "subscriptions"]


def results(t, request, **values):
    return t.service.read_results(actor(t), SubscriptionResultsQuery(id=request.id, **values))


def test_result_api_is_lazy_strict_owner_scoped_and_never_reads_other_owner_bodies(subscriptions):
    t = subscriptions
    own, other = create(t), create(t, member=True)
    statements = []

    def sql(_conn, _cursor, statement, *_):
        statements.append(statement)

    engine = t.service.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", sql)
    try:
        with TestClient(t.app) as client:
            login(client)

            def read(value):
                return post(
                    client,
                    "/internal/members/general",
                    {"intent": "read_workflow_subscription_results", "request": value},
                    accept=WORKSPACE_MEDIA_TYPE,
                )

            empty = read({"id": str(own.id)})
            assert empty.status_code == 200, empty.text
            assert empty.json()["results"] == [] and empty.json()["timezone"] == "UTC"
            for id in (other.id, uuid4()):
                statements.clear()
                response = read({"id": str(id)})
                assert response.status_code == 404 and "results" not in response.json()
                assert not any("FROM read_workflow_subscription_runs" in s for s in statements)
            for invalid in (
                {"limit": 9},
                {"limit": True},
                {"limit": "8"},
                {"before_ordinal": -1},
                {"before_ordinal": 2**63},
                {"before_ordinal": "0"},
                {"owner_id": str(t.s.member)},
                {"recipient": "UMEMBER"},
            ):
                assert read({"id": str(own.id), **invalid}).status_code == 422
    finally:
        event.remove(engine, "before_cursor_execute", sql)
    assert count(t, ReadSubscriptionRunRow) == count(t, NotificationOutbox) == 0
    assert count(t, ScheduledJobRow) == 2


def test_keyset_results_are_bounded_and_new_occurrences_do_not_duplicate_older_pages(
    subscriptions,
):
    t = subscriptions
    request = create(t)
    for day in range(11):
        t.s.clock[0] = request.first_at + timedelta(days=day)
        assert t.service.scheduler.run_once(CONTEXT).state == "completed"
        assert t.runs.run_once() == "ready"

    def no_read(*_):
        pytest.fail("Reading saved history executed a role query")

    runtime = t.service.sources.runtime
    t.service.sources.runtime = FunctionalReadRuntime(
        (bind_read_tool("vega.hardware.general", NodeInput, GeneralNode, no_read),)
    )
    statements = []

    def sql(_conn, _cursor, statement, *_):
        statements.append(statement)

    engine = t.service.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", sql)
    try:
        first = results(t, request)
        assert len(first.results) == 8 and first.next_before_ordinal == 3
        assert all("未知" in row.content.summary for row in first.results)
        assert all(row.delivery_state == "queued" for row in first.results)
        assert not any("count(" in s.lower() for s in statements)
        body_reads = [s for s in statements if "FROM read_workflow_subscription_runs" in s]
        assert len(body_reads) == 1 and "ORDER BY" in body_reads[0] and "LIMIT" in body_reads[0]
        assert not any(
            s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements
        )
    finally:
        event.remove(engine, "before_cursor_execute", sql)
        t.service.sources.runtime = runtime
    t.s.clock[0] += timedelta(days=1)
    assert t.service.scheduler.run_once(CONTEXT).state == "completed"
    assert t.runs.run_once() == "ready"
    before_counts = tuple(
        count(t, m) for m in (ReadSubscriptionRunRow, NotificationOutbox, ScheduledJobRow)
    )
    older = results(t, request, before_ordinal=first.next_before_ordinal)
    assert len(older.results) == 3 and older.next_before_ordinal is None
    assert not {row.run_id for row in first.results} & {row.run_id for row in older.results}
    assert older.results[-1].scheduled_for == request.first_at
    assert results(t, request, before_ordinal=0).results == ()
    assert (
        tuple(count(t, m) for m in (ReadSubscriptionRunRow, NotificationOutbox, ScheduledJobRow))
        == before_counts
    )
    assert not t.transport.sent
    stop(t, request)
    assert len(results(t, request).results) == 8, "Stopping retains saved history"


@pytest.mark.parametrize("delivery", ["delivered", "failed", "uncertain"])
def test_saved_results_distinguish_actual_delivery_outcome_without_resending(
    subscriptions, delivery
):
    t = subscriptions
    request = create(t)
    due(t, request)
    assert results(t, request).results[0].state == "pending"
    assert t.runs.run_once() == "ready"
    if delivery != "delivered":
        t.transport.error = NotificationDeliveryError(
            "FIXTURE_FAILURE", outcome_unknown=delivery == "uncertain"
        )
    assert t.dispatcher.run_once().state == delivery
    first = results(t, request).results[0]
    assert first.state == "ready" and first.content and first.delivery_state == delivery
    assert results(t, request).results[0] == first
    assert len(t.transport.sent) == 1


@pytest.mark.parametrize("corruption", ["body", "binding", "calendar"])
def test_malformed_saved_results_fail_closed(subscriptions, corruption):
    t = subscriptions
    request = create(t)
    due(t, request)
    assert t.runs.run_once() == "ready"

    def corrupt(row):
        if corruption == "body":
            row.canonical_result = '{"summary":"tampered"}'
        elif corruption == "binding":
            row.definition_fingerprint = "f" * 64
        else:
            row.scheduled_for += timedelta(seconds=1)

    if corruption != "body" and t.service.sessions.kw["bind"].dialect.name == "postgresql":
        # The native immutable-definition guard rejects these writes before they
        # reach the decoder. Keep it enabled, then test decoder defense in memory.
        with pytest.raises(DBAPIError, match="subscription definition is immutable"):
            with t.service.sessions.begin() as db:
                corrupt(db.scalar(select(ReadSubscriptionRunRow)))
        assert results(t, request).results[0].state == "ready"
        with t.service.sessions() as db:
            parent = db.get(ReadSubscriptionRow, str(request.id))
            row = db.scalar(select(ReadSubscriptionRunRow))
            corrupt(row)
            with pytest.raises(DomainError) as denied:
                t.service.result(row, parent)
    else:
        with t.service.sessions.begin() as db:
            corrupt(db.scalar(select(ReadSubscriptionRunRow)))
        with pytest.raises(DomainError) as denied:
            results(t, request)
    assert denied.value.code == "SUBSCRIPTION_UNAVAILABLE"
    assert not t.transport.sent


def test_node_revocation_hides_saved_content_but_keeps_own_execution_metadata(subscriptions):
    t = subscriptions
    request = create(t, member=True)
    due(t, request)
    assert t.runs.run_once() == "ready"
    t.s.graph.portal.members.administration.apply(
        context_admin(t),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=t.s.member,
                    role_name="member",
                    scope={"type": "global", "id": "*"},
                    present=False,
                ),
            )
        ),
    )
    page = t.service.read_results(actor(t, True), SubscriptionResultsQuery(id=request.id))
    assert page.results[0].state == "ready" and page.results[0].scheduled_for == request.first_at
    assert page.results[0].content is None and page.results[0].reason == "READ_ACCESS_CHANGED"
    t.s.graph.portal.members.administration.apply(
        context_admin(t),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=t.s.member,
                    role_name="fixture-reminder",
                    scope={"type": "global", "id": "*"},
                    present=False,
                ),
            )
        ),
    )
    with pytest.raises(DomainError) as denied:
        t.service.read_results(actor(t, True), SubscriptionResultsQuery(id=request.id))
    assert denied.value.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("change", ["node", "source"])
def test_postgres_revocation_committed_during_history_read_cannot_leak_saved_content(
    subscriptions, monkeypatch, change
):
    t = subscriptions
    if t.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Needs independent PostgreSQL read-committed authorization transactions")
    registry = t.service.sources.registry
    manifest = registry.builtins[0].model_copy(
        update={
            "plugin_id": "plugin.fixture.result_history",
            "provided_tools": ("plugin.fixture.result_history.run",),
        }
    )
    with t.service.sessions.begin() as db:
        registry.change(
            db,
            context(t.s.admin),
            SaveReadWorkflow(
                manifest_json=manifest.model_dump_json(),
                expected_revision=0,
                approved_permissions=manifest.permissions,
                enabled=True,
            ),
        )
    request = create(t, manifest=manifest, member=True)
    due(t, request)
    assert t.runs.run_once() == "ready"
    original = ReadSubscriptionRepository.history

    def changed(repo, owner, query):
        rows = original(repo, owner, query)
        if change == "source":
            with t.service.sessions.begin() as db:
                registry.change(
                    db,
                    context(t.s.admin),
                    ChangeReadWorkflowState(
                        plugin_id=manifest.plugin_id, expected_revision=1, state="disabled"
                    ),
                )
        else:
            t.s.graph.portal.members.administration.apply(
                context_admin(t),
                AdministrationBatch(
                    changes=(
                        BindRole(
                            user_id=t.s.member,
                            role_name="member",
                            scope={"type": "global", "id": "*"},
                            present=False,
                        ),
                    )
                ),
            )
        return rows

    monkeypatch.setattr(ReadSubscriptionRepository, "history", changed)
    page = t.service.read_results(actor(t, True), SubscriptionResultsQuery(id=request.id))
    assert page.results[0].content is None and page.results[0].reason == "READ_ACCESS_CHANGED"
    assert page.results[0].state == "ready" and not t.transport.sent
