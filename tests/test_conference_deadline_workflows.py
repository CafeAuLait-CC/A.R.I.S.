"""Conference dates are explicit user input and save only through the original owner review."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.core.scheduler.models import ScheduledJobRow
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.modules.reminders.models import ReminderRow
from aris.plugins.argument_resolution import resolve_argument
from aris.plugins.conference_workflow import (
    conference_bundle_manifest,
    conference_deadline_manifest,
)
from aris.plugins.handoff_schemas import ConfirmWorkflowReminders
from aris.plugins.manifest import ReadWorkflowManifest
from tests.test_member_portal_api import login, perform, post
from tests.test_member_portal_core import NOW
from tests.test_member_portal_core import members as members
from tests.test_personal_reminders import count, execution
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
    bundle = conference_bundle_manifest()
    deadline = bundle.steps[1].arguments["due_at"]
    assert resolve_argument(deadline, parameters(), {}, NOW) == "2027-02-01T11:59:00+00:00"
    for literal in (-1, 31, True, 1.5, "0"):
        invalid = bundle.model_dump(mode="json")
        invalid["steps"][1]["arguments"]["due_at"]["days_before"] = literal
        with pytest.raises(ValidationError):
            ReadWorkflowManifest.model_validate(invalid)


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


@pytest.mark.parametrize("conflicting_second", (False, True))
def test_conference_bundle_is_one_owner_review_and_atomic_with_original_core_replay(
    reminders, settings, conflicting_second
):
    s = reminders
    app, graph, handoffs = build(s, settings)
    manifest = conference_bundle_manifest()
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
        value = response.json()
        assert value["state"] == "completed" and value["attempted_calls"] == 2
        assert len(value["proposals"]) == 2 and count(s, ReminderRow) == 0
        request = ConfirmWorkflowReminders(tokens=tuple(p["token"] for p in value["proposals"]))
        grants = handoffs.batch_grants(request)
        assert [g.reminder.due_at for g in grants] == [
            datetime(2027, 1, 25, 11, 59, tzinfo=UTC),
            datetime(2027, 2, 1, 11, 59, tzinfo=UTC),
        ]
        with pytest.raises(ValidationError):
            ConfirmWorkflowReminders(tokens=(request.tokens[0], request.tokens[0]))
        for invalid in (
            (*request.tokens[:1], request.tokens[1] + "x"),
            (
                request.tokens[0],
                handoffs.signer.seal(
                    grants[1].model_copy(
                        update={"issued_at": grants[1].issued_at + timedelta(seconds=1)}
                    )
                ),
            ),
        ):
            with pytest.raises(DomainError):
                handoffs.batch_grants(ConfirmWorkflowReminders(tokens=invalid))
        with pytest.raises(DomainError) as foreign, s.manager.sessions.begin() as db:
            handoffs.execute_batch(db, execution(s, s.member), request)
        assert foreign.value.status == 403 and count(s, ReminderRow) == 0
        if conflicting_second:
            with s.manager.sessions.begin() as db:
                handoffs.reminders.create_in_transaction(
                    db,
                    execution(s),
                    grants[1].reminder.model_copy(update={"text": "Existing different content"}),
                )
        before = count(s, ReminderRow), count(s, ScheduledJobRow)
        submitted = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reminders", "parameters": request.model_dump(mode="json")},
            "conference-bundle-save",
        )
        assert submitted.status_code == 202, submitted.text
        outcome = submitted.json()["outcome"]
        confirmed = post(
            client,
            "/internal/commands/" + outcome["command_id"] + "/confirm",
            {"proof": outcome["proof"]},
            "conference-bundle-confirm",
        )
        assert confirmed.status_code == 202, confirmed.text
        worked = graph.worker.run_once()
        assert worked.state == ("failed" if conflicting_second else "succeeded")
        after = count(s, ReminderRow), count(s, ScheduledJobRow)
        assert after == (before if conflicting_second else (2, 2))
        if conflicting_second:
            with s.manager.sessions() as db:
                assert db.get(ReminderRow, str(grants[0].reminder.id)) is None
        s.clock[0] += timedelta(minutes=6)
        replay = post(
            client,
            "/internal/commands",
            {"command": "plugin.create_reminders", "parameters": request.model_dump(mode="json")},
            "conference-bundle-save",
        )
        assert (
            replay.status_code == 200
            and replay.json()["outcome"]["command_id"] == outcome["command_id"]
        )
        assert (count(s, ReminderRow), count(s, ScheduledJobRow)) == after
