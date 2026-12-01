"""Conference dates are explicit user input and save only through the original owner review."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.modules.reminders.models import ReminderRow
from aris.plugins.argument_resolution import resolve_argument
from aris.plugins.conference_workflow import conference_deadline_manifest
from aris.plugins.manifest import ReadWorkflowManifest
from tests.test_member_portal_api import login, perform, post
from tests.test_member_portal_core import NOW
from tests.test_member_portal_core import members as members
from tests.test_personal_reminders import count
from tests.test_personal_reminders import reminders as reminders
from tests.test_workflow_reminder_handoffs import build

__all__ = ["members", "reminders"]


def parameters(**changes):
    return {
        "conference": "ARIS synthetic deadline",
        "deadline": "2027-01-31T23:59",
        "deadline_timezone": "Etc/GMT+12",
        "days_before": "7",
        **changes,
    }


def test_deadline_calendar_templates_and_manifest_inputs_are_bounded_and_not_executable():
    manifest = conference_deadline_manifest()
    due = manifest.steps[0].arguments["due_at"]
    assert resolve_argument(due, parameters(), {}, NOW) == "2027-01-25T11:59:00+00:00"
    assert (
        resolve_argument(
            due,
            parameters(deadline="2027-03-16T09:00", deadline_timezone="America/New_York"),
            {},
            NOW,
        )
        == "2027-03-09T14:00:00+00:00"
    )
    for change in (
        {"deadline": "2027-01-31"},
        {"deadline": "2027-01-31T23:59Z"},
        {"deadline": "2027-02-30T23:59"},
        {"deadline": "2026-11-18T23:59"},
        {"deadline": "2027-12-31T23:59"},
        {"deadline_timezone": "unknown/zone"},
        {"deadline": "2027-03-14T02:30", "deadline_timezone": "America/New_York"},
        {"deadline": "2027-11-07T01:30", "deadline_timezone": "America/New_York"},
        *({"days_before": value} for value in ("00", "-1", "31", "1.5", "１")),
    ):
        with pytest.raises(DomainError) as invalid:
            resolve_argument(due, parameters(**change), {}, NOW)
        assert invalid.value.code == "PLUGIN_TIME_INVALID" and invalid.value.status == 422
    original = manifest.model_dump(mode="json")
    for template in (
        "{}",
        "{conference.__class__}",
        "{conference[0]}",
        "{conference!r}",
        "{conference:>20}",
        "{subject}",
        "{conference}{",
    ):
        value = manifest.model_dump(mode="json")
        value["steps"][0]["arguments"]["text"] = {"source": "text_template", "template": template}
        with pytest.raises(ValidationError):
            ReadWorkflowManifest.model_validate(value)
    for field in ("due_at", "text"):
        value = manifest.model_dump(mode="json")
        value["steps"][0]["arguments"][field] = original["steps"][0]["arguments"][
            "text" if field == "due_at" else "due_at"
        ]
        with pytest.raises(ValidationError):
            ReadWorkflowManifest.model_validate(value)
    value = manifest.model_dump(mode="json")
    value["parameters"][2]["choice_labels"]["not-an-option"] = "Unrelated"
    with pytest.raises(ValidationError):
        ReadWorkflowManifest.model_validate(value)


def test_conference_preview_saves_the_owner_exact_time_and_content_and_can_be_cancelled(
    reminders, settings
):
    s = reminders
    app, graph, handoffs = build(s, settings)
    manifest = conference_deadline_manifest()
    with TestClient(app) as client:
        login(client)
        response = post(
            client,
            "/internal/members/general",
            {
                "intent": "read_workflow",
                "request": {
                    "plugin_id": manifest.plugin_id,
                    "version": manifest.version,
                    "fingerprint": manifest.fingerprint,
                    "parameters": parameters(),
                },
            },
            accept=WORKSPACE_MEDIA_TYPE,
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["state"] == "completed" and result["attempted_calls"] == 1
        proposal = result["proposals"][0]
        grant = handoffs.signer.read(proposal["token"])
        expected = datetime(2027, 1, 25, 11, 59, tzinfo=UTC)
        assert grant.owner_id == s.admin and grant.reminder.due_at == expected
        assert "2027-01-31 23:59（AoE · UTC−12）" in grant.reminder.text
        assert not count(s, ReminderRow)
        result = perform(
            client,
            graph,
            "plugin.create_reminder",
            {"token": proposal["token"]},
            "conference-confirm-save",
        )
        assert result["outcome"]["state"] == "succeeded" and count(s, ReminderRow) == 1
        assert s.scheduler.next_due_at() == expected
        result = perform(
            client,
            graph,
            "reminder.cancel_own",
            {"id": str(grant.reminder.id), "expected_version": 1},
            "conference-confirm-cancel",
        )
        assert result["outcome"]["state"] == "succeeded" and s.scheduler.next_due_at() is None
