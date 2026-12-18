"""Explicit owner review after a registered pure query is replaced or re-enabled."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event

from aris.core.contracts import DomainError
from aris.plugins.registry_schemas import ChangeReadWorkflowState, SaveReadWorkflow
from aris.plugins.subscription_models import ReadSubscriptionRow
from aris.plugins.subscription_schemas import SubscriptionQuery, SubscriptionRescheduleDraft
from tests.test_read_subscription_rescheduling import confirmed
from tests.test_read_subscriptions import (
    actor,
    count,
    create,
    due,
    members,
    reminders,
    subscriptions,
)
from tests.test_workflow_registry import context

__all__ = ["members", "reminders", "subscriptions"]


def save(t, revision=0, **changes):
    registry = t.service.sources.registry
    manifest = registry.builtins[0].model_copy(
        update={
            "plugin_id": "plugin.fixture.renew",
            "provided_tools": ("plugin.fixture.renew.run",),
            "version": f"1.0.{revision}",
            **changes,
        }
    )
    with t.service.sessions.begin() as db:
        registry.change(
            db,
            context(t.s.admin),
            SaveReadWorkflow(
                manifest_json=manifest.model_dump_json(),
                expected_revision=revision,
                approved_permissions=manifest.permissions,
                enabled=True,
            ),
        )
    return manifest


def state(t, revision, action):
    with t.service.sessions.begin() as db:
        t.service.sources.registry.change(
            db,
            context(t.s.admin),
            ChangeReadWorkflowState(
                plugin_id="plugin.fixture.renew", expected_revision=revision, state=action
            ),
        )


def current(t):
    return t.service.read(actor(t), SubscriptionQuery()).subscriptions


def draft(t, row):
    return SubscriptionRescheduleDraft(
        previous={"id": row.id, "expected_version": row.version},
        replacement_id=uuid4(),
        first_at=t.s.clock[0] + timedelta(minutes=15),
        repeat=row.repeat,
        upgrade=row.upgrade,
    )


def test_compatible_upgrade_is_explicit_and_does_not_expose_or_replay_old_results(subscriptions):
    t = subscriptions
    request = create(t, manifest=save(t))
    due(t, request)
    assert t.runs.run_once() == "ready"
    assert "upgrade" not in current(t)[0].model_dump(mode="json")
    save(t, 1, name="Renamed query")
    row = current(t)[0]
    assert row.upgrade.name == "Renamed query"
    assert row.upgrade.source.revision == 2 and row.upgrade.source.version == "1.0.1"
    assert row.last_result.content is None and row.last_result.reason == "READ_ACCESS_CHANGED"
    assert t.dispatcher.run_once().state == "failed" and not t.transport.sent
    old = draft(t, row).model_copy(update={"upgrade": None})
    with pytest.raises(DomainError, match="workflow"):
        t.service.preview_reschedule(actor(t), old)
    with pytest.raises(DomainError) as denied:
        t.service.preview_reschedule(actor(t, True), draft(t, row))
    assert denied.value.code == "NOT_FOUND"
    preview = t.service.preview_reschedule(actor(t), draft(t, row))
    assert count(t, ReadSubscriptionRow) == 1
    assert preview.request.replacement.source == row.upgrade.source
    assert preview.request.replacement.parameters == request.parameters
    assert preview.request.upgrade == row.upgrade
    assert confirmed(t, preview)["state"] == "succeeded"
    new = current(t)[0]
    assert new.id != row.id and new.upgrade is None and new.name == "Renamed query"
    history = t.service.read(actor(t), SubscriptionQuery(state="history")).subscriptions[0]
    assert (
        history.id == row.id and history.state == "stopped" and history.last_result.content is None
    )
    due(t, preview.request.replacement)
    assert t.runs.run_once() == "ready" and t.dispatcher.run_once().state == "delivered"
    assert len(t.transport.sent) == 1


def test_same_version_after_reenable_needs_review_and_racing_change_rolls_back(subscriptions):
    t = subscriptions
    create(t, manifest=save(t))
    state(t, 1, "disabled")
    row = current(t)[0]
    assert row.source_issue == "unavailable" and row.upgrade is None
    state(t, 2, "enabled")
    row = current(t)[0]
    assert (
        row.upgrade.source.revision == 3
        and row.upgrade.source.fingerprint == row.source.fingerprint
    )
    preview = t.service.preview_reschedule(actor(t), draft(t, row))
    state(t, 3, "disabled")
    assert confirmed(t, preview)["code"] == "PLUGIN_CHANGED"
    assert count(t, ReadSubscriptionRow) == 1 and current(t)[0].state == "active"
    state(t, 4, "enabled")
    fresh = current(t)[0]
    assert fresh.upgrade.source.revision == 5
    assert confirmed(t, preview)["code"] == "PLUGIN_CHANGED"
    assert (
        confirmed(t, t.service.preview_reschedule(actor(t), draft(t, fresh)))["state"]
        == "succeeded"
    )


def test_incompatible_declaration_or_forged_destination_cannot_rebind(subscriptions):
    t = subscriptions
    create(t, manifest=save(t))
    save(t, 1, name="New query")
    row = current(t)[0]
    preview = t.service.preview_reschedule(actor(t), draft(t, row))
    change = preview.request
    for altered in (
        change.model_copy(update={"upgrade": None}),
        change.model_copy(update={"upgrade": row.upgrade.model_copy(update={"name": "Another"})}),
        change.model_copy(
            update={
                "replacement": change.replacement.model_copy(
                    update={"parameters": {"node_id": "node-b"}}
                )
            }
        ),
    ):
        assert confirmed(t, preview.model_copy(update={"request": altered}))["state"] == "failed"
    different = save(
        t,
        2,
        timeout_seconds=1 if t.service.sources.registry.builtins[0].timeout_seconds != 1 else 2,
    )
    assert current(t)[0].source_issue == "incompatible" and current(t)[0].upgrade is None
    forged = row.upgrade.model_copy(
        update={
            "source": row.upgrade.source.model_copy(
                update={
                    "revision": 3,
                    "fingerprint": different.fingerprint,
                    "version": different.version,
                }
            ),
            "name": different.name,
        }
    )
    with pytest.raises(DomainError) as error:
        t.service.preview_reschedule(actor(t), draft(t, row).model_copy(update={"upgrade": forged}))
    assert error.value.code == "PLUGIN_CHANGED"
    assert current(t)[0].state == "active" and count(t, ReadSubscriptionRow) == 1


def test_page_batches_revision_lookup_and_omits_unrelated_registrations(subscriptions):
    t = subscriptions
    manifest = save(t)
    for _ in range(3):
        create(t, manifest=manifest)
    create(t)
    save(t, 1)
    engine = t.service.sessions.kw["bind"]
    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "read_workflow_history" in statement:
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        rows = current(t)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(queries) == 1 and len(rows) == 4
    assert sum(row.upgrade is not None for row in rows) == 3
