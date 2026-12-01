from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.intelligence.dialogue_lifecycle import (
    CloseModelConversation,
    DialogueLimits,
    saved_limits,
)
from aris.intelligence.model_records import ModelConversationRow, ModelRunRow
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import AskModel
from tests.test_model_conversations import complete, members, models, request

__all__ = ["members", "models"]


def test_owner_ending_preserves_answers_replay_and_branch_but_not_new_turns(models):
    m = models
    first_request = request(m)
    run, _ = m.service.submit(m.member_actor, first_request)
    close = CloseModelConversation(conversation_id=run.conversation_id, expected_version=1)
    with pytest.raises(DomainError) as busy:
        m.service.close_conversation(m.member_actor, close)
    assert busy.value.code == "MODEL_BUSY"
    m.service.claim(m.member_actor, run.id)
    m.service.finish_run(m.member_actor, run.id, expected_owner=m.member, answer="Kept answer")
    before = m.service.read_conversation(m.member_actor, run.conversation_id)
    assert before.can_continue and before.conversation.limits is None
    with pytest.raises(DomainError) as other:
        m.service.close_conversation(m.actor, close)
    assert other.value.status == 404
    ended = m.service.close_conversation(m.member_actor, close)
    assert ended.ending.reason == "owner_ended" and ended.ending.at == m.clock[0]
    assert m.service.close_conversation(m.member_actor, close) == ended
    with m.manager.sessions() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditEntry)
                .where(AuditEntry.action == "model.conversation_ended")
            )
            == 1
        )
    after = m.service.read_conversation(m.member_actor, run.conversation_id)
    assert not after.can_continue and before.runs == after.runs
    duplicate, accepted = m.service.submit(m.member_actor, first_request)
    assert not accepted and duplicate.id == run.id and duplicate.answer == "Kept answer"
    with pytest.raises(DomainError) as stopped:
        m.service.submit(m.member_actor, request(m, previous=run))
    assert stopped.value.code == "MODEL_CONVERSATION_ENDED"
    branch, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="New branch",
            parent_conversation_id=run.conversation_id,
            parent_turn=1,
        ),
    )
    assert branch.conversation_id != run.conversation_id
    assert m.service.claim(m.member_actor, branch.id).history[-1].text == "Kept answer"


@pytest.mark.parametrize("reason", ("turn_limit", "expired"))
def test_optional_limits_stop_next_admission_and_allow_current_answer_to_finish(models, reason):
    m = models
    limits = (
        DialogueLimits(max_turns=1)
        if reason == "turn_limit"
        else DialogueLimits(accept_until=m.clock[0] + timedelta(minutes=2))
    )
    ask = request(m).model_copy(update={"dialogue_limits": limits})
    run, _ = m.service.submit(m.member_actor, ask)
    m.service.claim(m.member_actor, run.id)
    if reason == "expired":
        m.clock[0] = limits.accept_until
    view = m.service.read_conversation(m.member_actor, run.conversation_id)
    assert not view.can_continue and view.conversation.ending.reason == reason
    assert view.conversation.limits == limits
    m.service.finish_run(
        m.member_actor, run.id, expected_owner=m.member, answer="Allowed to finish"
    )
    assert m.service.submit(m.member_actor, ask)[0].answer == "Allowed to finish"
    with pytest.raises(DomainError) as stopped:
        m.service.submit(m.member_actor, request(m, previous=run))
    assert stopped.value.code == "MODEL_CONVERSATION_ENDED"
    with pytest.raises(ValidationError):
        AskModel.model_validate(
            {**request(m, previous=run).model_dump(), "dialogue_limits": limits.model_dump()}
        )
    with m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 1


def test_lifecycle_migration_keeps_nonempty_history_and_checks_paired_closure(models):
    m = models
    run, _ = complete(m)
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "0073")
    command.upgrade(cfg, "head")
    command.check(cfg)
    view = m.service.read_conversation(m.member_actor, run.conversation_id)
    assert view.runs[0].answer == run.answer and view.conversation.limits is None
    with pytest.raises(IntegrityError):
        with m.manager.sessions.begin() as db:
            db.execute(
                text("UPDATE model_conversations SET closed_at=:time WHERE id=:id"),
                {"time": m.clock[0], "id": str(run.conversation_id)},
            )
    m.service.close_conversation(
        m.member_actor,
        CloseModelConversation(conversation_id=run.conversation_id, expected_version=1),
    )
    with pytest.raises(RuntimeError, match="Retained dialogue lifecycle"):
        command.downgrade(cfg, "0073")
    assert (
        m.service.read_conversation(m.member_actor, run.conversation_id).runs[0].answer
        == run.answer
    )


def test_deadline_validation_and_canonical_limits_fail_without_creating_a_question(models):
    m = models
    for value in (True, 0, 2001, 1.2):
        with pytest.raises(ValidationError):
            DialogueLimits(max_turns=value)
    for value in (True, "-1", "NaN", "Infinity", "0.0000001", "1000000.000001"):
        with pytest.raises(ValidationError):
            DialogueLimits(max_cost_usd=value)
    assert DialogueLimits(max_cost_usd="0").model_dump_json() == '{"max_turns":2000}'
    assert saved_limits('{"max_turns":2000}').max_cost_usd == 0
    for raw in ("{}", '{"max_turns":true}', '{"max_turns":1,"accept_until":null}'):
        with pytest.raises(DomainError) as corrupt:
            saved_limits(raw)
        assert corrupt.value.status == 503
    for delta in (timedelta(seconds=59), timedelta(days=30, seconds=1)):
        ask = request(m).model_copy(
            update={"dialogue_limits": DialogueLimits(accept_until=m.clock[0] + delta)}
        )
        with pytest.raises(DomainError) as invalid:
            m.service.submit(m.member_actor, ask)
        assert invalid.value.status == 422
    with m.manager.sessions() as db:
        assert db.scalar(select(func.count()).select_from(ModelConversationRow)) == 0
        assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 0
    ask = request(m).model_copy(
        update={"dialogue_limits": DialogueLimits(accept_until=m.clock[0] + timedelta(minutes=1))}
    )
    run, accepted = m.service.submit(m.member_actor, ask)
    assert accepted
    m.clock[0] += timedelta(minutes=2)
    assert m.service.submit(m.member_actor, ask)[0].id == run.id


def test_token_threshold_sums_real_attempts_across_questions_and_preserves_replay(models):
    m = models
    payload = ModelRequest(
        instructions="Synthetic", messages=(ModelMessage(role="user", text="Q"),)
    )
    first_ask = request(m).model_copy(update={"dialogue_limits": DialogueLimits(max_tokens=100)})
    first, _ = m.service.submit(m.member_actor, first_ask)
    m.service.claim(m.member_actor, first.id)
    invocation = m.service.begin_invocation(m.member_actor, first.id, 1, payload)
    m.service.finish_invocation(
        invocation,
        ModelResult(
            outcome="failed", error_code="timeout", usage={"input_tokens": 40, "output_tokens": 20}
        ),
    )
    m.service.finish_run(m.member_actor, first.id, expected_owner=m.member, error_code="timeout")
    assert m.service.read_conversation(m.member_actor, first.conversation_id).can_continue
    assert (
        m.service.conversation_usage(
            m.member_actor, first.conversation_id
        ).totals.missing_cost_reports
        == 1
    )
    second_ask = request(m, previous=first)
    second, _ = m.service.submit(m.member_actor, second_ask)
    m.service.claim(m.member_actor, second.id)
    invocation = m.service.begin_invocation(m.member_actor, second.id, 1, payload)
    m.service.finish_invocation(
        invocation,
        ModelResult(
            outcome="completed",
            text="Current answer",
            usage={"input_tokens": 40, "output_tokens": 0},
        ),
    )
    reached = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert (
        reached.conversation.ending.reason == "token_limit"
        and reached.conversation.ending.at is None
    )
    assert not reached.can_continue
    m.service.finish_run(
        m.member_actor, second.id, expected_owner=m.member, answer="Current answer"
    )
    duplicate, created = m.service.submit(m.member_actor, second_ask)
    assert not created and duplicate.answer == "Current answer"
    assert m.service.submit(m.member_actor, first_ask)[0].id == first.id
    with pytest.raises(DomainError) as stopped:
        m.service.submit(m.member_actor, request(m, previous=second))
    assert stopped.value.code == "MODEL_CONVERSATION_ENDED"
    branch, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Fresh branch",
            parent_conversation_id=first.conversation_id,
            parent_turn=2,
        ),
    )
    assert (
        m.service.read_conversation(m.member_actor, branch.conversation_id).conversation.limits
        is None
    )


@pytest.mark.parametrize("threshold", (0, 100))
def test_token_missing_reports_only_block_configured_threshold_after_attempt_finishes(
    models, threshold
):
    m = models
    assert DialogueLimits().model_dump_json() == '{"max_turns":2000}'
    assert saved_limits('{"max_turns":2000}').max_tokens == 0
    for value in (True, -1, 1.5, 1_000_000_000_001):
        with pytest.raises(ValidationError):
            DialogueLimits(max_tokens=value)
    ask = request(m).model_copy(update={"dialogue_limits": DialogueLimits(max_tokens=threshold)})
    run, _ = m.service.submit(m.member_actor, ask)
    m.service.claim(m.member_actor, run.id)
    payload = ModelRequest(
        instructions="Synthetic", messages=(ModelMessage(role="user", text="Q"),)
    )
    invocation = m.service.begin_invocation(m.member_actor, run.id, 1, payload)
    assert (
        m.service.read_conversation(m.member_actor, run.conversation_id).conversation.ending is None
    )
    m.service.finish_invocation(
        invocation, ModelResult(outcome="completed", text="Kept", usage={"input_tokens": 7})
    )
    m.service.finish_run(m.member_actor, run.id, expected_owner=m.member, answer="Kept")
    view = m.service.read_conversation(m.member_actor, run.conversation_id)
    if threshold:
        assert not view.can_continue and view.conversation.ending.reason == "usage_unverified"
        with pytest.raises(DomainError) as stopped:
            m.service.submit(m.member_actor, request(m, previous=run))
        assert stopped.value.code == "MODEL_CONVERSATION_ENDED"
    else:
        assert view.can_continue and view.conversation.ending is None
        assert m.service.submit(m.member_actor, request(m, previous=run))[1]
    assert m.service.submit(m.member_actor, ask)[0].answer == "Kept"


def test_postgres_close_and_continue_have_one_owner_visible_winner(models):
    m = models
    if m.manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL dialogue admission row locking")
    run, _ = complete(m)
    barrier = Barrier(2)

    def close():
        barrier.wait()
        try:
            m.service.close_conversation(
                m.member_actor,
                CloseModelConversation(conversation_id=run.conversation_id, expected_version=1),
            )
            return "ended"
        except DomainError as error:
            return error.code

    def follow():
        barrier.wait()
        try:
            m.service.submit(m.member_actor, request(m, previous=run))
            return "accepted"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(close), pool.submit(follow)
        result = (a.result(timeout=10), b.result(timeout=10))
    assert result in {
        ("ended", "MODEL_CONVERSATION_ENDED"),
        ("MODEL_CONVERSATION_CHANGED", "accepted"),
    }
    with m.manager.sessions() as db:
        row = db.get(ModelConversationRow, str(run.conversation_id))
        assert (row.closed_reason, row.version) in {(None, 2), ("owner_ended", 1)}


def test_cost_threshold_uses_original_attempt_rates_and_counts_failures_without_reposting(models):
    from tests.test_model_pricing import price, save

    m = models
    save(m, pricing=price("1000", "0"))
    first_ask = request(m).model_copy(
        update={"dialogue_limits": DialogueLimits(max_cost_usd="0.1")}
    )
    first, _ = m.service.submit(m.member_actor, first_ask)
    m.service.claim(m.member_actor, first.id)
    payload = ModelRequest(instructions="Fixture", messages=(ModelMessage(role="user", text="Q"),))
    one = m.service.begin_invocation(m.member_actor, first.id, 1, payload)
    m.service.finish_invocation(
        one,
        ModelResult(
            outcome="failed", error_code="timeout", usage={"input_tokens": 60, "output_tokens": 0}
        ),
    )
    m.service.finish_run(m.member_actor, first.id, expected_owner=m.member, error_code="timeout")
    assert m.service.read_conversation(m.member_actor, first.conversation_id).can_continue
    save(m, pricing=price("2000", "0"))
    second_ask = request(m, previous=first)
    second, _ = m.service.submit(m.member_actor, second_ask)
    m.service.claim(m.member_actor, second.id)
    two = m.service.begin_invocation(m.member_actor, second.id, 1, payload)
    save(m, pricing=price("3000", "0"))  # An in-flight attempt keeps its old price.
    m.service.finish_invocation(
        two,
        ModelResult(
            outcome="completed",
            text="Current answer",
            usage={"input_tokens": 20, "output_tokens": 0},
        ),
    )
    view = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert not view.can_continue and view.conversation.ending.reason == "cost_limit"
    assert view.conversation.ending.at is None
    totals = m.service.conversation_usage(m.member_actor, first.conversation_id).totals
    assert (
        totals.full_cost_usd == Decimal("0.100000000")
        and totals.attempts == 2
        and totals.failed == 1
    )
    m.service.finish_run(
        m.member_actor, second.id, expected_owner=m.member, answer="Current answer"
    )
    assert m.service.submit(m.member_actor, second_ask)[0].answer == "Current answer"
    assert m.service.submit(m.member_actor, first_ask)[0].id == first.id
    with pytest.raises(DomainError) as stopped:
        m.service.submit(m.member_actor, request(m, previous=second))
    assert stopped.value.code == "MODEL_CONVERSATION_ENDED"
    with pytest.raises(DomainError) as other:
        m.service.read_conversation(m.actor, first.conversation_id)
    assert other.value.status == 404
    branch, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="New branch",
            parent_conversation_id=first.conversation_id,
            parent_turn=2,
            dialogue_limits=DialogueLimits(max_cost_usd="0.1"),
        ),
    )
    assert (
        m.service.conversation_usage(m.member_actor, branch.conversation_id).totals.full_cost_usd
        == 0
    )
    assert (
        m.service.read_conversation(m.member_actor, branch.conversation_id).conversation.ending
        is None
    )


@pytest.mark.parametrize("threshold", ("0", "0.1"))
def test_unknown_cost_only_stops_an_explicit_cost_threshold_after_the_attempt_finishes(
    models, threshold
):
    m = models
    ask = request(m).model_copy(update={"dialogue_limits": DialogueLimits(max_cost_usd=threshold)})
    run, _ = m.service.submit(m.member_actor, ask)
    m.service.claim(m.member_actor, run.id)
    one = m.service.begin_invocation(
        m.member_actor,
        run.id,
        1,
        ModelRequest(instructions="Fixture", messages=(ModelMessage(role="user", text="Q"),)),
    )
    assert (
        m.service.read_conversation(m.member_actor, run.conversation_id).conversation.ending is None
    )
    m.service.finish_invocation(
        one,
        ModelResult(
            outcome="completed", text="Answer", usage={"input_tokens": 7, "output_tokens": 1}
        ),
    )
    m.service.finish_run(m.member_actor, run.id, expected_owner=m.member, answer="Answer")
    view = m.service.read_conversation(m.member_actor, run.conversation_id)
    assert (
        m.service.conversation_usage(m.member_actor, run.conversation_id).totals.full_cost_usd
        is None
    )
    if Decimal(threshold):
        assert not view.can_continue and view.conversation.ending.reason == "cost_unverified"
        with pytest.raises(DomainError) as stopped:
            m.service.submit(m.member_actor, request(m, previous=run))
        assert stopped.value.code == "MODEL_CONVERSATION_ENDED"
    else:
        assert view.can_continue and view.conversation.ending is None
        assert m.service.submit(m.member_actor, request(m, previous=run))[1]
    assert m.service.submit(m.member_actor, ask)[0].answer == "Answer"
