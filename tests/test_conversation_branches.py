"""Owner branches preserve an exact immutable text cutoff without changing the parent."""

import asyncio
import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select

from aris.core.contracts import DomainError
from aris.intelligence.model_evidence import ModelReadEvidence
from aris.intelligence.model_pricing import ModelPricing
from aris.intelligence.model_records import ModelConversationRow, ModelInvocationRow
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import AskModel
from tests.test_member_portal_core import members as members
from tests.test_model_conversations import request
from tests.test_model_workspace import chat, execute
from tests.test_model_workspace import models as models


def finish(m, query, answer="Source answer"):
    row, _ = m.service.submit(m.member_actor, query)
    execution = m.service.claim(m.member_actor, row.id)
    m.service.finish_run(m.member_actor, row.id, expected_owner=m.member, answer=answer)
    return m.service.read_run(m.member_actor, row.id), execution


def branch(m, source, prompt="Branch question"):
    return AskModel(
        connection_id=m.connection.id,
        client_request_id=uuid4(),
        prompt=prompt,
        parent_conversation_id=source.conversation_id,
        parent_turn=source.turn_index,
    )


def test_branch_uses_only_selected_prefix_and_keeps_parent_and_evidence_ownership(models):
    m = models
    first, _ = finish(m, request(m, "Root marker"), "Root answer")
    second, _ = finish(m, request(m, "Later secret", first), "Later answer")
    query = branch(m, first)
    child, _ = m.service.submit(m.member_actor, query)
    execution = m.service.claim(m.member_actor, child.id)
    assert [v.text for v in execution.history] == ["Root marker", "Root answer"]
    assert child.conversation_id != first.conversation_id and child.turn_index == 1
    assert child.parent.through_turn == 1 and child.parent.depth == 1
    evidence = ModelReadEvidence(
        id=uuid4(),
        tool="vega.hardware.general",
        role_id="vega",
        read_at=m.clock[0],
        facts={"status": "unknown"},
    )
    m.service.record_evidence(m.member_actor, child.id, evidence, expected_owner=m.member)
    m.service.finish_run(m.member_actor, child.id, expected_owner=m.member, answer="Branch answer")
    saved = m.service.read_run(m.member_actor, child.id)
    assert saved.parent == child.parent and saved.evidence == (evidence,)
    assert (
        m.service.read_conversation(m.member_actor, first.conversation_id).conversation.version == 2
    )
    third, _ = finish(m, request(m, "Even later secret", second), "Future answer")
    continued, execution = finish(m, request(m, "Continue branch", saved))
    assert [v.text for v in execution.history] == [
        "Root marker",
        "Root answer",
        query.prompt,
        "Branch answer",
    ]
    assert continued.parent == saved.parent and continued.context_turns == 2
    assert (
        m.service.read_conversation(m.member_actor, continued.conversation_id).parent
        == saved.parent
    )
    replay, created = m.service.submit(m.member_actor, query)
    assert replay.id == saved.id and not created
    assert (
        m.service.read_conversation(m.member_actor, third.conversation_id).conversation.version == 3
    )


def test_branch_rejects_other_owners_incomplete_turns_changed_models_and_purposes(models):
    m = models
    root, _ = finish(m, request(m))
    with pytest.raises(DomainError) as denied:
        m.service.submit(m.actor, branch(m, root))
    assert denied.value.status == 404
    for patch in ({"parent_turn": 2}, {"purpose": "chat"}):
        with pytest.raises(DomainError) as changed:
            m.service.submit(m.member_actor, branch(m, root).model_copy(update=patch))
        assert changed.value.status == 409
    pending, _ = m.service.submit(m.member_actor, request(m, "Not completed"))
    with pytest.raises(DomainError):
        m.service.submit(m.member_actor, branch(m, pending))
    m.service.cancel(m.member_actor, pending.id)
    for patch in (
        {"parent_turn": None},
        {"parent_conversation_id": None},
        {"conversation_id": root.conversation_id, "expected_version": 1},
    ):
        with pytest.raises(ValidationError):
            AskModel.model_validate(branch(m, root).model_dump() | patch)
    changed = m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={
                "expected_version": 1,
                "configuration": m.request.configuration.model_copy(
                    update={"model": "different-model"}
                ),
            }
        ),
    )
    assert changed.version == 2
    with pytest.raises(DomainError):
        m.service.submit(m.member_actor, branch(m, root))
    with m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelConversationRow)) == 2


def test_parent_depth_and_text_budget_apply_to_the_entire_inherited_history(models):
    m = models
    source = None
    for index in range(20):
        source, _ = finish(m, request(m, "Root " + str(index), source), "Answer " + str(index))
    for depth in range(1, 9):
        source, execution = finish(m, branch(m, source, "Branch " + str(depth)))
        assert source.parent.depth == depth and execution.run.context_turns == 16
        assert execution.run.context_omitted == depth + 3
    with pytest.raises(DomainError):
        m.service.submit(m.member_actor, branch(m, source))
    first, _ = finish(m, request(m, "Large first"), "a" * 65536)
    last, _ = finish(m, request(m, "Large last", first), "b" * 65536)
    bounded, execution = finish(m, branch(m, last))
    assert execution.run.context_turns == 1 and execution.run.context_omitted == 1
    assert [v.text for v in execution.history] == [last.prompt, last.answer]
    assert bounded.parent.history_turns == 2


@pytest.mark.parametrize("protocol", ["chat_completions", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("switch_model", (False, True))
def test_branch_text_history_is_sent_under_the_original_purpose_and_protocol(
    models, protocol, switch_model
):
    m = models
    if protocol != "chat_completions" and not switch_model:
        m.connection = m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={
                    "connection_id": uuid4(),
                    "configuration": m.request.configuration.model_copy(
                        update={"protocol": protocol}
                    ),
                }
            ),
        )
    root_query = (
        request(m, "Selected source").model_copy(update={"purpose": "chat"})
        if protocol == "openai_responses"
        else request(m, "Selected source")
    )
    root, _ = finish(m, root_query, "Source marker")
    finish(m, request(m, "Excluded future", root), "Future secret")
    if switch_model:
        m.connection = m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={
                    "connection_id": uuid4(),
                    "configuration": m.request.configuration.model_copy(
                        update={"protocol": protocol, "model": "branch-model"}
                    ),
                }
            ),
        )
    sent = []

    def respond(query):
        value = json.loads(query.content)
        sent.append(value)
        text = json.dumps(value)
        assert (
            "Source marker" in text
            and "Excluded future" not in text
            and "Future secret" not in text
        )
        if protocol == "openai_responses":
            from tests.test_model_providers import response_body, sse

            return sse(response_body())
        if protocol == "anthropic_messages":
            return httpx.Response(
                200,
                json={
                    "id": "fixture",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Hello"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 3},
                },
            )
        return httpx.Response(200, json=chat("Hello"))

    async def run(runner):
        query = branch(m, root)
        if switch_model:
            query = query.model_copy(
                update={
                    "confirm_model_change": True,
                    "expected_connection_version": m.connection.version,
                }
            )
        row, _ = m.service.submit(m.member_actor, query)
        runner.launch(m.member_actor, m.member, row.id)
        await runner.wait(row.id)
        return m.service.read_run(m.member_actor, row.id)

    saved = asyncio.run(execute(m, run, respond))
    assert saved.state == "completed" and saved.parent and len(sent) == 1
    assert saved.purpose == root.purpose
    assert saved.parent.model_change_confirmed == switch_model
    if switch_model:
        assert sent[0]["model"] == "branch-model"
    if root.purpose == "chat":
        assert "general conversation mode" in json.dumps(sent[0]) and "tools" not in sent[0]


@pytest.mark.parametrize("source_change", ("different_connection", "updated_connection"))
def test_confirmed_model_branch_keeps_cutoff_target_prices_and_original_dialogue(
    models, source_change
):
    m = models
    first, _ = finish(
        m, request(m, "Root marker").model_copy(update={"purpose": "chat"}), "Selected answer"
    )
    finish(m, request(m, "Later secret", first), "Excluded answer")
    original = m.service.read_conversation(m.member_actor, first.conversation_id)
    fields = dict(
        configuration=m.request.configuration.model_copy(update={"model": "alternate-model"}),
        pricing=ModelPricing(input_usd_per_million="2", output_usd_per_million="10"),
    )
    if source_change == "different_connection":
        target = m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={
                    **fields,
                    "connection_id": uuid4(),
                    "credential": SecretStr("alternate-provider-key"),
                }
            ),
        )
        m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={"expected_version": 1, "enabled": False, "credential": None}
            ),
        )
    else:
        target = m.service.save_connection(
            m.actor,
            m.request.model_copy(update={**fields, "expected_version": 1, "credential": None}),
        )
    query = branch(m, first).model_copy(update={"connection_id": target.id})
    with pytest.raises(DomainError) as ordinary:
        m.service.submit(m.member_actor, query)
    assert ordinary.value.code == "MODEL_CONVERSATION_CHANGED"
    confirmed = query.model_copy(
        update={"confirm_model_change": True, "expected_connection_version": target.version}
    )
    child, created = m.service.submit(m.member_actor, confirmed)
    assert created and child.parent.model_change_confirmed and child.purpose == "chat"
    assert child.connection_id == target.id and child.conversation_id != first.conversation_id
    execution = m.service.claim(m.member_actor, child.id)
    assert execution.configuration.model == "alternate-model"
    assert [message.text for message in execution.history] == ["Root marker", "Selected answer"]
    if source_change == "different_connection":
        assert execution.credential.get_secret_value() == "alternate-provider-key"
    invocation = m.service.begin_invocation(
        m.member_actor,
        child.id,
        1,
        ModelRequest(
            instructions="Fixture", messages=(ModelMessage(role="user", text=confirmed.prompt),)
        ),
    )
    m.service.finish_invocation(
        invocation,
        ModelResult(
            outcome="completed",
            text="Alternate answer",
            usage={"input_tokens": 7, "output_tokens": 3},
        ),
    )
    m.service.finish_run(
        m.member_actor, child.id, expected_owner=m.member, answer="Alternate answer"
    )
    replay, created = m.service.submit(m.member_actor, confirmed)
    assert not created and replay.id == child.id and replay.parent.model_change_confirmed
    with pytest.raises(DomainError) as changed_consent:
        m.service.submit(
            m.member_actor,
            confirmed.model_copy(
                update={"confirm_model_change": False, "expected_connection_version": None}
            ),
        )
    assert changed_consent.value.code == "CONFLICT"
    saved = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert saved.runs == original.runs and saved.conversation == original.conversation
    usage = m.service.conversation_usage(m.member_actor, child.conversation_id)
    assert usage.totals.attempts == 1 and usage.totals.full_cost_usd == Decimal("0.000044")
    follow, execution = finish(
        m,
        request(m, "Continue selected model", replay).model_copy(
            update={"connection_id": target.id}
        ),
    )
    assert follow.parent == child.parent and execution.configuration.model == "alternate-model"


def test_model_change_confirmation_is_bound_to_owner_scope_purpose_and_current_version(models):
    m = models
    first, _ = finish(m, request(m))
    ordinary = branch(m, first)
    for patch in (
        {"confirm_model_change": True},
        {"expected_connection_version": 1},
        {"confirm_model_change": "true", "expected_connection_version": 1},
        {"confirm_model_change": True, "expected_connection_version": 0},
        {
            "confirm_model_change": True,
            "expected_connection_version": 1,
            "parent_conversation_id": None,
            "parent_turn": None,
        },
    ):
        with pytest.raises(ValidationError):
            AskModel.model_validate(ordinary.model_dump() | patch)
    assert "confirm_model_change" not in ordinary.model_dump()
    assert "expected_connection_version" not in ordinary.model_dump()
    query = ordinary.model_copy(
        update={"confirm_model_change": True, "expected_connection_version": 1}
    )
    for patch, status in (
        ({"expected_connection_version": 2}, 409),
        ({"purpose": "chat"}, 409),
        ({"parent_turn": 2}, 409),
    ):
        with pytest.raises(DomainError) as rejected:
            m.service.submit(m.member_actor, query.model_copy(update=patch))
        assert rejected.value.status == status
    with pytest.raises(DomainError) as other:
        m.service.submit(m.actor, query)
    assert other.value.status == 404
    private = m.service.save_connection(
        m.actor, m.request.model_copy(update={"connection_id": uuid4(), "shared": False})
    )
    with pytest.raises(DomainError) as private_target:
        m.service.submit(m.member_actor, query.model_copy(update={"connection_id": private.id}))
    assert private_target.value.status == 403
    with m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelConversationRow)) == 1
    admitted, _ = m.service.submit(m.member_actor, query)
    m.service.save_connection(
        m.actor,
        m.request.model_copy(update={"expected_version": 1, "shared": False, "credential": None}),
    )
    with pytest.raises(DomainError) as revoked:
        m.service.claim(m.member_actor, admitted.id)
    assert revoked.value.status == 403
    with m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelInvocationRow)) == 0
    m.service.cancel(m.member_actor, admitted.id)
