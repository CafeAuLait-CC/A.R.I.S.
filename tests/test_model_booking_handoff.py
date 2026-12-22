"""Only human confirmation writes after a fresh, owner-scoped booking preview."""

from datetime import timedelta

import pytest
from sqlalchemy import delete, update

from aris.core.access.models import RoleBinding
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.modules.nova.models import Reservation
from aris.modules.vega.models import Node
from tests.test_member_booking import BOOKING, command, prepare
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_api import post
from tests.test_member_portal_core import MEMBER_TOKEN, NOW
from tests.test_member_portal_core import members as members
from tests.test_member_reservation_changes import confirm
from tests.test_model_reservation_handoff import capture, queues
from tests.test_model_workspace_api import login, save
from tests.test_model_workspace_api import model_app as model_app


def booking_setup(model_app, portal):
    client, executor, _ = model_app
    _, graph, manager, admin = portal
    connection = save(client, login(client)).json()["id"]
    headers = login(client, MEMBER_TOKEN)
    actor = ExternalCommandActor(
        subject=ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER"),
        request_id="fixture-model-booking",
    )
    owner = executor.service.current_owner(actor)
    prepare(manager, owner, admin)
    executor.tools = graph.functional_reads
    parameters = {
        "gpu_uuid": "GPU-bookable-a",
        "start_at": (NOW + timedelta(hours=1)).isoformat(),
        "end_at": (NOW + timedelta(hours=2)).isoformat(),
        "purpose": "Explicit user booking purpose",
    }
    return client, graph, manager, owner, headers, connection, parameters


def suggestion(client, headers, result):
    return client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "reservation_suggestion",
            "run_id": result["id"],
            "evidence_id": result["evidence"][0]["id"],
        },
    )


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
@pytest.mark.parametrize("operation", ["create", "extend"])
@pytest.mark.parametrize("conversation_purpose", ["resources", "nova"])
def test_model_booking_previews_only_write_after_current_core_confirmation(
    model_app, portal, operation, conversation_purpose
):
    client, graph, manager, owner, headers, connection, parameters = booking_setup(
        model_app, portal
    )
    target = None
    if operation == "extend":
        target = command(client, graph, "reservation.create", parameters, "fixture-original")[
            "reservation"
        ]
        parameters = {
            "reservation_id": target["id"],
            "expected_version": 1,
            "new_end_at": (NOW + timedelta(hours=2, minutes=15)).isoformat(),
        }
    before = queues(manager)
    result, count = capture(
        model_app,
        headers,
        connection,
        target,
        operation,
        tool="nova_reservations_" + operation + "_preview",
        arguments=parameters,
        purpose=conversation_purpose,
    )
    assert result["purpose"] == conversation_purpose
    assert count == 2 and len(result["reservation_suggestions"]) == 1
    assert result["reservation_suggestions"][0]["operation"] == operation
    assert queues(manager) == before
    response = suggestion(client, headers, result)
    assert response.status_code == 200, response.text
    proposal = response.json()["proposal"]["proposal"]
    assert proposal["assessment"]["code"] == "AVAILABLE"
    assert proposal["final_admission_required"] is True and queues(manager) == before
    request = post(
        client,
        "/internal/commands",
        {
            "command": proposal["command"],
            "parameters": proposal["parameters"],
        },
        "model-booking-prepare",
    )
    assert request.status_code == 202, request.text
    outcome = request.json()["outcome"]
    assert outcome["state"] == "awaiting_confirmation" and graph.worker.run_once() is None
    confirm(client, outcome, "model-booking-confirm")
    assert graph.worker.run_once().state == "succeeded"
    review = client.get("/internal/commands/" + outcome["command_id"] + "/review").json()
    saved = review["outcome"]["result"]["reservation"]
    with manager.sessions() as db:
        row = db.get(Reservation, saved["id"])
        assert row.owner_id == str(owner) and row.status == "confirmed"
    assert saved["version"] == (1 if operation == "create" else 2)
    assert suggestion(client, headers, result).status_code == 409
    foreign_headers = login(client)
    assert suggestion(client, foreign_headers, result).status_code == 404


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_booking_suggestions_refuse_changed_version_expiry_and_revoked_permissions(
    model_app, portal, members
):
    client, graph, manager, owner, headers, connection, params = booking_setup(model_app, portal)
    original = command(client, graph, "reservation.create", params, "fixture-create")["reservation"]
    extension = {
        "reservation_id": original["id"],
        "expected_version": 1,
        "new_end_at": (NOW + timedelta(hours=2, minutes=30)).isoformat(),
    }
    result, _ = capture(
        model_app,
        headers,
        connection,
        None,
        "extend",
        tool="nova_reservations_extend_preview",
        arguments=extension,
    )
    command(
        client,
        graph,
        "reservation.extend",
        {**extension, "reason": "Changed elsewhere"},
        "fixture-extend",
    )
    assert suggestion(client, headers, result).status_code == 409
    create = {
        **params,
        "start_at": (NOW + timedelta(hours=4)).isoformat(),
        "end_at": (NOW + timedelta(hours=5)).isoformat(),
    }
    current, _ = capture(
        model_app,
        headers,
        connection,
        None,
        "create",
        tool="nova_reservations_create_preview",
        arguments=create,
    )
    before = queues(manager)
    with manager.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(owner)))
    assert suggestion(client, headers, current).status_code == 403
    members[-1][0] += timedelta(minutes=5)
    assert suggestion(client, headers, current).json()["error"]["code"] == "MODEL_PROPOSAL_EXPIRED"
    assert queues(manager) == before


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_stale_or_unauthorized_booking_preview_never_offers_a_button(model_app, portal):
    client, _, manager, _, headers, connection, params = booking_setup(model_app, portal)
    before = queues(manager)
    for patch in ({"gpu_uuid": "GPU-bookable-b"}, {}):
        if not patch:
            with manager.sessions.begin() as db:
                db.execute(
                    update(Node)
                    .where(Node.id == "node-a")
                    .values(telemetry_at=NOW - timedelta(hours=1))
                )
        result, _ = capture(
            model_app,
            headers,
            connection,
            None,
            "create",
            tool="nova_reservations_create_preview",
            arguments={**params, **patch},
        )
        assert result["reservation_suggestions"] == []
        if patch:
            assert result["evidence"][0]["error_code"] == "PERMISSION_DENIED"
        else:
            assert result["evidence"][0]["facts"]["proposal"]["assessment"]["code"] == "STALE_DATA"
    assert queues(manager) == before


@pytest.mark.parametrize("portal", [BOOKING], indirect=True)
def test_earlier_end_never_uses_extension_or_creates_a_command(model_app, portal):
    client, graph, manager, _, headers, connection, params = booking_setup(model_app, portal)
    original = command(client, graph, "reservation.create", params, "fixture-create")["reservation"]
    before = queues(manager)
    result, _ = capture(
        model_app,
        headers,
        connection,
        None,
        "extend",
        tool="nova_reservations_extend_preview",
        arguments={
            "reservation_id": original["id"],
            "expected_version": 1,
            "new_end_at": (NOW + timedelta(minutes=90)).isoformat(),
        },
    )
    assert result["evidence"][0]["error_code"] == "RESERVATION_END_EARLIER"
    assert not result["reservation_suggestions"] and queues(manager) == before
