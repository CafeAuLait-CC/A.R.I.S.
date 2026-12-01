"""Failed history stays intact while explicit recovery sends only completed context."""

from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select

from aris.core.contracts import DomainError
from aris.intelligence.dialogue_lifecycle import CloseModelConversation
from aris.intelligence.model_evidence import ModelParentReference
from aris.intelligence.model_records import ModelConversationRow, ModelInvocationRow
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import AskModel
from tests.test_conversation_branches import finish
from tests.test_member_portal_core import members as members
from tests.test_model_conversations import request
from tests.test_model_workspace import models as models


@pytest.mark.parametrize("prefix_count", (0, 2))
def test_failed_question_recovery_keeps_exact_prefix_owner_usage_and_replay(models, prefix_count):
    m = models
    source = None
    expected = []
    for index in range(prefix_count):
        query = request(m, "Prior question " + str(index), source)
        source, _ = finish(m, query.model_copy(update={"purpose": "chat"}), "Prior answer")
        expected += [query.prompt, "Prior answer"]
    query = request(m, "Failed question", source).model_copy(update={"purpose": "chat"})
    failed, _ = m.service.submit(m.member_actor, query)
    m.service.claim(m.member_actor, failed.id)
    invocation = m.service.begin_invocation(
        m.member_actor,
        failed.id,
        1,
        ModelRequest(
            instructions="Fixture", messages=(ModelMessage(role="user", text=query.prompt),)
        ),
    )
    m.service.finish_invocation(
        invocation,
        ModelResult(outcome="failed", error_code="provider_unavailable", usage={"input_tokens": 3}),
    )
    m.service.finish_run(
        m.member_actor,
        failed.id,
        expected_owner=m.member,
        error_code="provider_unavailable",
        interrupted=prefix_count == 0,
    )
    original = m.service.read_run(m.member_actor, failed.id)
    old_usage = m.service.conversation_usage(m.member_actor, failed.conversation_id)
    if prefix_count == 0:
        m.service.close_conversation(
            m.member_actor,
            CloseModelConversation(
                conversation_id=failed.conversation_id, expected_version=failed.turn_index
            ),
        )
    target = m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={
                "connection_id": uuid4(),
                "configuration": m.request.configuration.model_copy(update={"model": "alternate"}),
                "credential": SecretStr("fixture-alternate-key"),
            }
        ),
    )
    if prefix_count == 0:
        m.service.save_connection(
            m.actor,
            m.request.model_copy(
                update={"expected_version": 1, "enabled": False, "credential": None}
            ),
        )
    recovery = AskModel(
        connection_id=target.id,
        client_request_id=uuid4(),
        prompt=query.prompt,
        purpose="chat",
        recover_run_id=failed.id,
        confirm_model_change=True,
        expected_connection_version=target.version,
    )
    for patch, status in (({"purpose": "nova"}, 409), ({"expected_connection_version": 99}, 409)):
        with pytest.raises(DomainError) as denied:
            m.service.submit(m.member_actor, recovery.model_copy(update=patch))
        assert denied.value.status == status
    with pytest.raises(DomainError) as cross_user:
        m.service.submit(m.actor, recovery)
    assert cross_user.value.status == 404
    child, created = m.service.submit(m.member_actor, recovery)
    assert created and child.parent.failed_run_id == failed.id
    assert child.parent.history_turns == prefix_count and child.parent.model_change_confirmed
    execution = m.service.claim(m.member_actor, child.id)
    assert [item.text for item in execution.history] == expected
    assert execution.configuration.model == "alternate" and execution.run.purpose == "chat"
    assert execution.credential.get_secret_value() == "fixture-alternate-key"
    m.service.finish_run(
        m.member_actor, child.id, expected_owner=m.member, answer="Recovered answer"
    )
    assert m.service.read_run(m.member_actor, failed.id) == original
    assert m.service.conversation_usage(m.member_actor, failed.conversation_id) == old_usage
    if prefix_count == 0:
        assert (
            m.service.read_conversation(
                m.member_actor, failed.conversation_id
            ).conversation.ending.reason
            == "owner_ended"
        )
    replay, created = m.service.submit(m.member_actor, recovery)
    assert not created and replay.id == child.id
    with m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelInvocationRow)) == 1
        assert db.scalar(select(func.count()).select_from(ModelConversationRow)) == 2
    # An explicit continuation may advance the source, but never expands a saved recovery cutoff.
    if prefix_count:
        finish(m, request(m, "Later excluded question", original), "Later excluded answer")
        with pytest.raises(DomainError) as stale:
            m.service.submit(
                m.member_actor, recovery.model_copy(update={"client_request_id": uuid4()})
            )
        assert stale.value.code == "MODEL_CONVERSATION_CHANGED"
    next_run, next_execution = finish(
        m,
        request(m, "Continue recovery", replay).model_copy(update={"connection_id": target.id}),
    )
    assert [item.text for item in next_execution.history] == expected + [
        query.prompt,
        "Recovered answer",
    ]
    assert next_run.parent == replay.parent


@pytest.mark.parametrize("state", ("pending", "completed", "cancelled"))
def test_recovery_refuses_nonfailed_sources_and_requires_explicit_scoped_consent(models, state):
    m = models
    source, _ = m.service.submit(m.member_actor, request(m))
    if state == "completed":
        m.service.claim(m.member_actor, source.id)
        m.service.finish_run(m.member_actor, source.id, expected_owner=m.member, answer="Kept")
    elif state == "cancelled":
        m.service.cancel(m.member_actor, source.id)
    data = dict(
        connection_id=m.connection.id,
        client_request_id=uuid4(),
        prompt="New question",
        recover_run_id=source.id,
        confirm_model_change=True,
        expected_connection_version=m.connection.version,
    )
    for patch in (
        {"confirm_model_change": False, "expected_connection_version": None},
        {"parent_conversation_id": source.conversation_id, "parent_turn": 1},
        {"conversation_id": source.conversation_id, "expected_version": 1},
    ):
        with pytest.raises(ValidationError):
            AskModel.model_validate(data | patch)
    with pytest.raises(ValidationError):
        ModelParentReference(
            conversation_id=source.conversation_id, through_turn=1, depth=1, history_turns=0
        )
    with pytest.raises(DomainError) as rejected:
        m.service.submit(m.member_actor, AskModel(**data))
    assert rejected.value.code == "MODEL_CONVERSATION_CHANGED"
