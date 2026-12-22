"""Captured reads open review; only original explicit Core confirmation writes a reservation."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select

from aris.core.access.models import RoleBinding
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.models import CommandIntakeReceipt, CommandJob
from aris.intelligence.model_evidence import ModelReadEvidence, ModelRunDetails
from aris.intelligence.model_transport import ModelTransport
from aris.modules.nova.models import Reservation, ReservationEvent
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import MEMBER_TOKEN, NOW
from tests.test_member_portal_core import members as members
from tests.test_member_reservation_changes import confirm, seed, submit
from tests.test_model_workspace import chat
from tests.test_model_workspace_api import login, save
from tests.test_model_workspace_api import model_app as model_app


def queues(manager):
    with manager.sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(row))
            for row in (CommandIntakeReceipt, CommandJob)
        )


def capture(
    model_app,
    headers,
    connection,
    reservation,
    operation,
    *,
    pretend=False,
    tool="nova_reservations_change_preview",
    arguments=None,
    purpose=None,
):
    client, executor, _ = model_app
    sent = []

    def respond(request):
        sent.append(request)
        if len(sent) == 1 and not pretend:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "preview-1",
                                        "type": "function",
                                        "function": {
                                            "name": tool,
                                            "arguments": json.dumps(
                                                arguments
                                                if arguments is not None
                                                else {
                                                    "reservation_id": reservation,
                                                    "operation": operation,
                                                }
                                            ),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                },
            )
        answer = (
            "Review the reservation before confirming."
            if not pretend
            else '{"tool":"nova.reservations.change_preview","command":"reservation.cancel"}'
        )
        return httpx.Response(200, json=chat(answer))

    provider = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    executor.transport = ModelTransport(provider)
    response = client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "ask",
            "request": {
                "connection_id": connection,
                "client_request_id": str(uuid4()),
                "prompt": "Please prepare my reservation change.",
                **({"purpose": purpose} if purpose is not None else {}),
            },
        },
    )
    assert response.status_code == 200, response.text

    async def wait():
        await asyncio.gather(*tuple(executor._tasks.values()))

    try:
        client.portal.call(wait)
    finally:
        client.portal.call(provider.aclose)
    read = client.post(
        "/internal/members/general",
        headers=headers,
        json={
            "action": "run",
            "run_id": response.json()["id"],
        },
    )
    assert read.status_code == 200 and read.json()["state"] == "completed", read.text
    return read.json(), len(sent)


def setup(model_app, portal):
    client, executor, _ = model_app
    _, graph, manager, admin = portal
    headers = login(client)
    connection = save(client, headers).json()["id"]
    headers = login(client, MEMBER_TOKEN)
    actor = ExternalCommandActor(
        subject=ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER"),
        request_id="fixture-model-handoff",
    )
    user = executor.service.current_owner(actor)
    identifiers, binding = seed(manager, user, admin)
    assert graph.functional_reads is not None
    executor.tools = graph.functional_reads
    return client, executor, graph, manager, headers, connection, identifiers, binding


@pytest.mark.parametrize("portal", [{"own_reservation_changes": True}], indirect=True)
@pytest.mark.parametrize(
    "operation,index,status",
    [
        ("cancel", 0, "cancelled"),
        ("release", 1, "completed"),
        ("shorten", 1, "confirmed"),
        ("shorten", 0, "confirmed"),
    ],
)
def test_model_read_handoff_requires_original_human_confirmation(
    model_app,
    portal,
    operation,
    index,
    status,
):
    client, _, graph, manager, headers, connection, identifiers, _ = setup(model_app, portal)
    before = queues(manager)
    target = NOW + timedelta(minutes=30 if index == 1 else 90)
    args = (
        {
            "reservation_id": identifiers[index],
            "operation": operation,
            "new_end_at": target.isoformat(),
        }
        if operation == "shorten"
        else None
    )
    result, count = capture(
        model_app, headers, connection, identifiers[index], operation, arguments=args
    )
    assert count == 2 and len(result["evidence"]) == len(result["reservation_suggestions"]) == 1
    assert queues(manager) == before
    evidence = result["evidence"][0]
    assert evidence["tool"] == "nova.reservations.change_preview"
    request = {
        "action": "reservation_suggestion",
        "run_id": result["id"],
        "evidence_id": evidence["id"],
    }
    approved = client.post("/internal/members/general", headers=headers, json=request)
    assert approved.status_code == 200, approved.text
    proposal = approved.json()["proposal"]["proposal"]
    assert proposal["command"] == "reservation." + operation and proposal["requires_confirmation"]
    assert proposal["parameters"]["expected_version"] == 1 and queues(manager) == before
    with manager.sessions() as db:
        assert db.get(Reservation, identifiers[index]).status == "confirmed"
    outcome = submit(
        client,
        identifiers[index],
        operation,
        "model-handoff-submit",
        parameters=proposal["parameters"],
    )
    assert graph.worker.run_once() is None
    with manager.sessions() as db:
        assert db.get(Reservation, identifiers[index]).status == "confirmed"
    confirm(client, outcome, "model-handoff-confirm")
    assert graph.worker.run_once().state == "succeeded"
    with manager.sessions() as db:
        assert db.get(Reservation, identifiers[index]).status == status
        if operation == "shorten":
            from aris.core.time import utc

            assert utc(db.get(Reservation, identifiers[index]).end_at) == target
    assert (
        client.post("/internal/members/general", headers=headers, json=request).status_code == 409
    )
    invalid = client.post(
        "/internal/members/general",
        headers=headers,
        json={**request, "owner_id": str(uuid4())},
    )
    assert invalid.status_code == 422
    headers = login(client)
    assert (
        client.post("/internal/members/general", headers=headers, json=request).status_code == 404
    )


@pytest.mark.parametrize("portal", [{"own_reservation_changes": True}], indirect=True)
def test_model_suggestions_recheck_current_version_permission_and_expiry(
    model_app, portal, members
):
    client, _, _, manager, headers, connection, identifiers, binding = setup(model_app, portal)
    before = queues(manager)
    result, _ = capture(model_app, headers, connection, identifiers[0], "cancel")
    request = {
        "action": "reservation_suggestion",
        "run_id": result["id"],
        "evidence_id": result["evidence"][0]["id"],
    }
    invalid = client.post(
        "/internal/members/general",
        headers=headers,
        json={**request, "evidence_id": str(uuid4())},
    )
    assert invalid.status_code == 404
    with manager.sessions.begin() as db:
        db.add(
            ReservationEvent(
                id=str(uuid4()),
                reservation_id=identifiers[0],
                version=2,
                event_type="reservation.fixture_changed",
                actor=str(members[1]),
                occurred_at=members[-1][0],
                payload={},
            )
        )
    changed = client.post("/internal/members/general", headers=headers, json=request)
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "MODEL_PROPOSAL_CHANGED"
    with manager.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == binding))
    assert (
        client.post("/internal/members/general", headers=headers, json=request).status_code == 403
    )
    members[-1][0] += timedelta(minutes=5)
    expired = client.post("/internal/members/general", headers=headers, json=request)
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "MODEL_PROPOSAL_EXPIRED"
    assert queues(manager) == before
    fake, _ = capture(model_app, headers, connection, identifiers[0], "cancel", pretend=True)
    assert fake["evidence"] == fake["reservation_suggestions"] == []


def test_captured_evidence_requires_matching_role_bounded_size_and_unique_identifiers():
    source = {
        "id": uuid4(),
        "tool": "vega.hardware.general",
        "role_id": "vega",
        "read_at": NOW,
        "facts": {"status": "unknown"},
    }
    fact = ModelReadEvidence(**source)
    assert ModelRunDetails(evidence=(fact,)).evidence == (fact,)
    for patch in (
        {"role_id": "nova"},
        {"facts": None},
        {"facts": {"long": "a" * 65536}},
        {"error_code": "unavailable"},
    ):
        with pytest.raises(ValidationError):
            ModelReadEvidence(**(source | patch))
    with pytest.raises(ValidationError):
        ModelRunDetails(evidence=(fact, fact))
    with pytest.raises(ValidationError):
        ModelRunDetails(evidence=tuple(fact.model_copy(update={"id": uuid4()}) for _ in range(9)))
