from uuid import uuid4

import pytest

from aris.core.contracts import DomainError
from aris.intelligence.dialogue_lifecycle import CloseModelConversation
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import AskModel
from tests.test_model_conversations import members, models, request

__all__ = ["members", "models"]


def test_dialogue_totals_keep_pending_failed_interrupted_calls_and_do_not_recharge_parent(models):
    m = models
    payload = ModelRequest(
        instructions="Synthetic", messages=(ModelMessage(role="user", text="Q"),)
    )
    first, _ = m.service.submit(m.member_actor, request(m))
    pending = m.service.conversation_usage(m.member_actor, first.conversation_id)
    assert pending.accepted_questions == 1 and pending.totals.attempts == pending.in_progress == 0
    m.service.claim(m.member_actor, first.id)
    invocation = m.service.begin_invocation(m.member_actor, first.id, 1, payload)
    m.service.finish_invocation(
        invocation,
        ModelResult(
            outcome="completed", text="Answer", usage={"input_tokens": 100, "output_tokens": 20}
        ),
    )
    m.service.finish_run(m.member_actor, first.id, expected_owner=m.member, answer="Answer")
    second, _ = m.service.submit(m.member_actor, request(m, previous=first))
    m.service.claim(m.member_actor, second.id)
    invocation = m.service.begin_invocation(m.member_actor, second.id, 1, payload)
    m.service.finish_invocation(
        invocation, ModelResult(outcome="failed", error_code="timeout", usage={"output_tokens": 5})
    )
    m.service.finish_run(m.member_actor, second.id, expected_owner=m.member, error_code="timeout")
    third, _ = m.service.submit(m.member_actor, request(m, previous=second))
    m.service.claim(m.member_actor, third.id)
    m.service.begin_invocation(m.member_actor, third.id, 1, payload)
    running = m.service.conversation_usage(m.member_actor, first.conversation_id)
    assert (
        running.accepted_questions == 3
        and running.totals.attempts == 3
        and running.in_progress == 1
    )
    assert running.totals.known_input_tokens == 100 and running.totals.known_output_tokens == 25
    assert running.totals.missing_input_reports == 2 and running.totals.missing_output_reports == 1
    assert running.totals.missing_cost_reports == 3 and running.totals.full_cost_usd is None
    m.service.recover()
    m.service.close_conversation(
        m.member_actor,
        CloseModelConversation(conversation_id=first.conversation_id, expected_version=3),
    )
    saved = m.service.conversation_usage(m.member_actor, first.conversation_id)
    assert saved.in_progress == 0
    assert saved.totals.completed == saved.totals.failed == saved.totals.interrupted == 1
    assert saved.totals.known_input_tokens == running.totals.known_input_tokens
    branch, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Branch",
            parent_conversation_id=first.conversation_id,
            parent_turn=1,
        ),
    )
    own_branch = m.service.conversation_usage(m.member_actor, branch.conversation_id)
    assert own_branch.accepted_questions == 1 and own_branch.totals.attempts == 0
    assert own_branch.totals.known_input_tokens == own_branch.totals.known_output_tokens == 0
    assert m.service.conversation_usage(m.member_actor, first.conversation_id) == saved


def test_current_owner_cannot_read_another_dialogue_usage_even_as_administrator(models):
    m = models
    run, _ = m.service.submit(m.member_actor, request(m))
    for actor, identifier in ((m.actor, run.conversation_id), (m.member_actor, uuid4())):
        with pytest.raises(DomainError) as denied:
            m.service.conversation_usage(actor, identifier)
        assert denied.value.status == 404
