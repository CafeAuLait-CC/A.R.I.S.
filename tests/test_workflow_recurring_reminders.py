"""A recurring declaration only starts the original owner-confirmed calendar series."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.modules.reminders.models import ReminderRow, ReminderSeriesRow
from aris.modules.reminders.recurrence import next_occurrence
from aris.modules.reminders.schemas import ReminderQuery
from aris.plugins.builtins import WORKFLOW_CAPABILITIES
from aris.plugins.host import ReadWorkflowHost, RunReadWorkflow
from aris.plugins.manifest import ReadWorkflowManifest
from aris.plugins.recurring_reminder_workflow import recurring_reminder_manifest
from aris.plugins.trial import TrialReadWorkflow
from tests.test_member_portal_api import login, perform, post
from tests.test_personal_reminders import CONTEXT, count, members, reminders
from tests.test_workflow_reminder_changes import change
from tests.test_workflow_reminder_handoffs import build

__all__ = ["members", "reminders"]


def preview(client, *, first="2026-11-20T09:00", frequency="daily", timezone="UTC"):
    manifest = recurring_reminder_manifest()
    return post(
        client,
        "/internal/members/general",
        {
            "intent": "read_workflow",
            "request": {
                "plugin_id": manifest.plugin_id,
                "version": manifest.version,
                "fingerprint": manifest.fingerprint,
                "parameters": {
                    "text": "Synthetic recurring extension",
                    "first": first,
                    "frequency": frequency,
                    "timezone": timezone,
                },
            },
        },
        accept=WORKSPACE_MEDIA_TYPE,
    )


@pytest.mark.parametrize("frequency,next_day", (("daily", 21), ("weekdays", 23), ("weekly", 27)))
def test_declaration_confirmation_preserves_original_recurring_schedule_and_stop(
    reminders, settings, frequency, next_day
):
    s = reminders
    app, graph, handoffs = build(s, settings)
    with TestClient(app) as client:
        login(client)
        response = preview(client, frequency=frequency)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["state"] == "completed" and result["attempted_calls"] == 1
        assert len(result["proposals"]) == 1
        proposal = result["proposals"][0]
        token = proposal["token"]
        grant = handoffs.signer.read(token)
        assert grant.reminder.repeat.frequency == frequency
        assert grant.reminder.repeat.timezone == "UTC" and grant.reminder.repeat.until is None
        assert grant.expires_at == s.clock[0] + timedelta(minutes=5)
        assert count(s, ReminderRow) == count(s, ReminderSeriesRow) == 0
        assert count(s, NotificationOutbox) == 0 and s.scheduler.next_due_at() is None
        saved = perform(
            client, graph, "plugin.create_reminder", {"token": token}, "workflow-repeating-create"
        )
        assert saved["outcome"]["result"]["repeat"]["rule"]["frequency"] == frequency
        assert count(s, ReminderRow) == count(s, ReminderSeriesRow) == 1
        assert count(s, NotificationOutbox) == 0
        s.clock[0] += timedelta(minutes=6)
        duplicate = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reminder", "parameters": {"token": token}},
            "workflow-repeating-create",
        )
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"]
        assert duplicate.json()["outcome"]["result"] == saved["outcome"]["result"]
        s.clock[0] = grant.reminder.due_at
        assert s.scheduler.run_once(CONTEXT).state == "completed"
        future = s.service.read(s.subject, ReminderQuery()).reminders[0]
        assert future.due_at == datetime(2026, 11, next_day, 9, tzinfo=UTC)
        assert future.repeat.series_id == grant.reminder.id
        assert count(s, ReminderRow) == 2 and count(s, NotificationOutbox) == 1
        assert s.dispatcher.run_once().state == "delivered" and len(s.transport.sent) == 1
        stopping = change(client, future, operation="cancel")
        assert stopping.status_code == 200, stopping.text
        cancelled = perform(
            client,
            graph,
            "plugin.cancel_reminder",
            {"token": stopping.json()["reminder_change_proposals"][0]["token"]},
            "workflow-repeating-stop",
        )
        assert cancelled["outcome"]["result"]["repeat"]["state"] == "cancelled"
        assert s.scheduler.next_due_at() is None
        assert not s.service.read(s.subject, ReminderQuery()).reminders
        history = s.service.read(s.subject, ReminderQuery(state="history")).reminders
        assert len(history) == 2 and all(row.repeat.state == "cancelled" for row in history)
        s.clock[0] += timedelta(days=8)
        assert s.scheduler.run_once(CONTEXT).state == "idle"
        assert s.dispatcher.run_once() is None and len(s.transport.sent) == 1


def test_calendar_inputs_are_explicit_bounded_and_do_not_expand_query_trials(reminders, settings):
    s = reminders
    app, graph, handoffs = build(s, settings)
    manifest = recurring_reminder_manifest()
    for changes in (
        {"compatible_sdk": 1, "entry": "declarative_read_v1"},
        {"steps": [{**manifest.steps[0].model_dump(mode="json"), "capability": "nova.quota.mine"}]},
    ):
        with pytest.raises(ValidationError):
            ReadWorkflowManifest.model_validate({**manifest.model_dump(mode="json"), **changes})
    actor = ExternalCommandActor(subject=s.subject, request_id="fixture-repeating-trial")
    with pytest.raises(DomainError) as denied:
        handoffs.registry.trial_declaration(
            actor,
            TrialReadWorkflow(manifest_json=manifest.model_dump_json()),
            graph.functional_reads,
        )
    assert denied.value.code == "PLUGIN_TRIAL_QUERY_ONLY"
    host = ReadWorkflowHost(graph.functional_reads, approved_capabilities=WORKFLOW_CAPABILITIES)
    host.install(manifest, approved_permissions=frozenset(manifest.permissions))
    request = RunReadWorkflow(
        plugin_id=manifest.plugin_id,
        version=manifest.version,
        fingerprint=manifest.fingerprint,
        parameters={
            "text": "Explicit calendar",
            "first": "2027-03-13T09:00",
            "frequency": "daily",
            "timezone": "America/New_York",
        },
    )
    prepared = host.prepare(request).tasks[0].call.arguments
    from aris.modules.reminders.schemas import PreviewReminderCreation

    content = PreviewReminderCreation.model_validate(prepared)
    assert content.due_at == datetime(2027, 3, 13, 14, tzinfo=UTC)
    assert next_occurrence(content.due_at, content.repeat, content.due_at).due_at == datetime(
        2027, 3, 14, 13, tzinfo=UTC
    )
    with TestClient(app) as client:
        login(client)
        for first in ("2027-03-14T02:30", "2027-11-07T01:30", "2027-02-30T09:00"):
            rejected = preview(client, first=first, timezone="America/New_York")
            assert rejected.status_code == 422, rejected.text
            assert rejected.json()["error"]["code"] == "PLUGIN_TIME_INVALID"
        for parameters in ({"timezone": "unknown/zone"}, {"frequency": "hourly"}):
            assert preview(client, **parameters).status_code == 422
        weekend = preview(client, first="2026-11-21T09:00", frequency="weekdays")
        assert weekend.status_code == 200 and weekend.json()["state"] != "completed"
        assert not weekend.json().get("proposals")
    assert count(s, ReminderRow) == count(s, ReminderSeriesRow) == count(s, NotificationOutbox) == 0
