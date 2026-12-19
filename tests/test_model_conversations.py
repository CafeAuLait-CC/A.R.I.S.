"""Conversation ownership, optimistic concurrency, bounded context and provider replay."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text, update

from aris.core.contracts import DomainError
from aris.intelligence.dialogue_lifecycle import DialogueLimits
from aris.intelligence.model_records import ModelConversationRow, ModelRunRow
from aris.intelligence.model_repo import ModelRepository
from aris.intelligence.model_workspace_schemas import AskModel, RenameModelConversation
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import chat, execute
from tests.test_model_workspace import models as models


def request(m, prompt="First question", previous=None):
    return AskModel(
        connection_id=m.connection.id,
        client_request_id=uuid4(),
        prompt=prompt,
        conversation_id=previous.conversation_id if previous else None,
        expected_version=previous.turn_index if previous else None,
    )


def complete(m, *, previous=None, prompt="First question", answer="Remembered answer"):
    run, _ = m.service.submit(m.member_actor, request(m, prompt, previous))
    execution = m.service.claim(m.member_actor, run.id)
    m.service.finish_run(m.member_actor, run.id, expected_owner=m.member, answer=answer)
    return m.service.read_run(m.member_actor, run.id), execution


def test_origin_is_reused_without_skipping_latest_scope_on_older_pages(models, monkeypatch):
    m = models
    last = None
    for _ in range(3):
        last, _ = complete(m, previous=last)
    reads = []
    original = ModelRepository.details_at_turn

    def trace(repo, owner, identifier, turn):
        assert owner == m.member and identifier == last.conversation_id
        reads.append(turn)
        return original(repo, owner, identifier, turn)

    monkeypatch.setattr(ModelRepository, "details_at_turn", trace)
    head = m.service.read_conversation(m.member_actor, last.conversation_id)
    assert reads == [3]
    for _ in range(3):
        last, _ = complete(m, previous=last)
    reads.clear()
    recent = m.service.read_conversation(m.member_actor, last.conversation_id)
    assert reads == [6, 1]
    reads.clear()
    older = m.service.read_conversation(
        m.member_actor, last.conversation_id, before_turn=recent.before_turn
    )
    assert reads == [6]
    assert [run.turn_index for run in older.runs] == [1, 2]
    assert head.purpose == older.purpose == recent.purpose
    assert head.parent is older.parent is recent.parent is None


def test_conversation_updated_window_is_half_open_and_uses_absolute_time(models):
    m = models
    start = m.clock[0]
    first, _ = complete(m, prompt="At boundary")
    m.clock[0] += timedelta(hours=1)
    second, _ = complete(m, prompt="After boundary")
    offset = timezone(timedelta(hours=-7))
    window = {
        "updated_from": start.astimezone(offset),
        "updated_until": m.clock[0].astimezone(offset),
    }
    page = m.service.conversations(m.member_actor, search="boundary", purpose="resources", **window)
    assert [row.id for row in page.items] == [first.conversation_id]
    assert not m.service.conversations(m.actor, **window).items
    assert second.conversation_id != first.conversation_id
    for invalid in (
        {"updated_from": start},
        {"updated_until": start},
        {"updated_from": start, "updated_until": start},
        {"updated_from": start.replace(tzinfo=None), "updated_until": m.clock[0]},
    ):
        with pytest.raises(DomainError, match="valid conversation period"):
            m.service.conversations(m.member_actor, **invalid)


def test_purpose_filter_uses_first_turn_preserves_literal_search_and_owner_pagination(models):
    m = models
    selected = []
    for index in range(23):
        purpose = "chat" if index < 21 else "resources"
        run, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt=f"Shared_% title {index}",
                purpose=purpose,
            ),
        )
        m.service.claim(m.member_actor, run.id)
        m.service.finish_run(
            m.member_actor, run.id, expected_owner=m.member, answer="Retained answer"
        )
        if purpose == "chat":
            selected.append(run.conversation_id)
    # An administrator's matching private dialogue must not enter the member page.
    run, _ = m.service.submit(
        m.actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Shared_% other",
            purpose="chat",
        ),
    )
    m.service.claim(m.actor, run.id)
    m.service.finish_run(m.actor, run.id, expected_owner=m.admin, answer="Private")
    window = {"updated_from": m.clock[0], "updated_until": m.clock[0] + timedelta(days=1)}
    first = m.service.conversations(m.member_actor, purpose="chat", search="_%", **window)
    assert (
        len(first.items) == 20 and first.before and all(item.id in selected for item in first.items)
    )
    second = m.service.conversations(
        m.member_actor,
        purpose="chat",
        search="_%",
        before=first.before,
        before_id=first.before_id,
        **window,
    )
    assert len(second.items) == 1 and second.before is None
    assert {item.id for item in (*first.items, *second.items)} == set(selected)
    assert len(m.service.conversations(m.member_actor, purpose="resources").items) == 2
    assert not m.service.conversations(m.member_actor, purpose="nova").items
    for purpose in ("vega", "lyra", "nova"):
        focused, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt=purpose,
                purpose=purpose,
            ),
        )
        m.service.claim(m.member_actor, focused.id)
        m.service.finish_run(m.member_actor, focused.id, expected_owner=m.member, answer="Own fact")
        assert [
            item.id for item in m.service.conversations(m.member_actor, purpose=purpose).items
        ] == [focused.conversation_id]
    # An older first-turn result without an explicit purpose has the original resources default.
    with m.manager.sessions.begin() as db:
        legacy = db.scalar(select(ModelRunRow).where(ModelRunRow.id == str(run.id)))
        details = json.loads(legacy.result_details)
        details.pop("purpose", None)
        db.execute(
            update(ModelRunRow)
            .where(ModelRunRow.id == legacy.id)
            .values(result_details=json.dumps(details))
        )
    assert not m.service.conversations(m.actor, purpose="chat").items
    assert len(m.service.conversations(m.actor, purpose="resources").items) == 1
    assert not m.service.conversations(m.member_actor, purpose="chat", search="no-match").items
    with pytest.raises(DomainError) as invalid:
        m.service.conversations(m.member_actor, purpose="any")
    assert invalid.value.status == 422


def test_search_followups_is_optional_literal_and_does_not_search_answers(models):
    m = models
    first, _ = complete(m, prompt="Before")
    second, _ = complete(m, previous=first, prompt="FIND_%/路径")
    complete(m, previous=second, prompt="again find_%/路径")
    complete(m, prompt="Another", answer="find_%/路径")
    complete(m, prompt="findABC/路径")
    term = "find_%/路径"
    assert not m.service.conversations(m.member_actor, search=term).items
    for actor, purpose, expected in (
        (m.member_actor, "resources", [first.conversation_id]),
        (m.member_actor, "chat", []),
        (m.actor, "resources", []),
    ):
        page = m.service.conversations(actor, search=term, include_prompts=True, purpose=purpose)
        assert [row.id for row in page.items] == expected
        assert "路径" not in page.model_dump_json()
    with pytest.raises(DomainError):
        m.service.conversations(m.member_actor, search="\x00", include_prompts=True)


def test_title_changes_and_literal_search_keep_ownership_turns_parent_history_and_cost(models):
    m = models
    first, _ = complete(m, prompt="GPU_100% notes")
    complete(m, prompt="GPUx100Y unrelated")
    other, _ = m.service.submit(
        m.actor,
        AskModel(
            connection_id=m.connection.id, client_request_id=uuid4(), prompt="GPU_100% private"
        ),
    )
    m.service.claim(m.actor, other.id)
    m.service.finish_run(m.actor, other.id, expected_owner=m.admin, answer="Other owner's answer")
    original = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert [row.id for row in m.service.conversations(m.member_actor, search="gPu_100%").items] == [
        first.conversation_id
    ]
    assert len(m.service.conversations(m.member_actor, search="%").items) == 1
    rename = RenameModelConversation(
        conversation_id=first.conversation_id,
        expected_version=1,
        expected_title=original.conversation.title,
        title="  Research 🔭  ",
    )
    changed = m.service.rename_conversation(m.member_actor, rename)
    assert changed.title == "Research 🔭" and changed.version == 1
    assert m.service.rename_conversation(m.member_actor, rename) == changed
    assert m.service.read_conversation(m.member_actor, first.conversation_id).runs == original.runs
    assert [row.id for row in m.service.conversations(m.member_actor, search="research").items] == [
        first.conversation_id
    ]
    assert not m.service.conversations(m.member_actor, search="%").items
    by_question = m.service.conversations(m.member_actor, search="%", include_prompts=True)
    assert [item.id for item in by_question.items] == [first.conversation_id]
    with pytest.raises(DomainError) as denied:
        m.service.rename_conversation(m.actor, rename)
    assert denied.value.status == 404
    with pytest.raises(DomainError) as stale:
        m.service.rename_conversation(
            m.member_actor, rename.model_copy(update={"title": "Another title"})
        )
    assert stale.value.status == 409
    for title in (" ", "Two\nlines"):
        with pytest.raises(ValidationError):
            RenameModelConversation.model_validate({**rename.model_dump(), "title": title})
    branch, _ = m.service.submit(
        m.member_actor,
        AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Branch question",
            parent_conversation_id=first.conversation_id,
            parent_turn=1,
        ),
    )
    execution = m.service.claim(m.member_actor, branch.id)
    assert [(message.role, message.text) for message in execution.history] == [
        ("user", first.prompt),
        ("assistant", first.answer),
    ]
    m.service.finish_run(m.member_actor, branch.id, expected_owner=m.member, answer="Branch answer")
    assert (
        m.service.read_conversation(m.member_actor, first.conversation_id).conversation.version == 1
    )


def test_postgres_two_title_editors_cannot_overwrite_each_other(models, database_url):
    if not database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL concurrent title editors")
    m = models
    first, _ = complete(m)
    original = m.service.read_conversation(m.member_actor, first.conversation_id).conversation

    def rename(title):
        try:
            return m.service.rename_conversation(
                m.member_actor,
                RenameModelConversation(
                    conversation_id=original.id,
                    expected_version=original.version,
                    expected_title=original.title,
                    title=title,
                ),
            ).title
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(rename, ("First title", "Second title")))
    assert outcomes.count("MODEL_CONVERSATION_CHANGED") == 1
    current = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert (
        current.conversation.title in {"First title", "Second title"}
        and current.conversation.version == 1
    )


def test_saved_turns_continue_server_history_and_duplicate_is_recovered_before_version_check(
    models,
):
    m = models
    first, execution = complete(m, prompt="The marker is amethyst.")
    assert not execution.history
    second_request = request(m, "What is the marker?", first)
    second, created = m.service.submit(m.member_actor, second_request)
    execution = m.service.claim(m.member_actor, second.id)
    assert created and execution.run.turn_index == 2 and execution.run.context_turns == 1
    assert [(v.role, v.text) for v in execution.history] == [
        ("user", first.prompt),
        ("assistant", first.answer),
    ]
    duplicate, created = m.service.submit(m.member_actor, second_request)
    assert not created and duplicate.id == second.id
    with pytest.raises(DomainError, match="Reload this conversation"):
        m.service.submit(m.member_actor, request(m, "Stale window", first))
    m.service.finish_run(m.member_actor, second.id, expected_owner=m.member, answer="amethyst")
    view = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert view.conversation.version == 2 and len(view.runs) == 2
    assert view.can_continue
    assert m.service.workspace(m.member_actor).recent_runs == ()
    assert m.service.workspace(m.member_actor).conversations[0].id == first.conversation_id


def test_administrator_cannot_read_or_continue_another_members_conversation(models):
    m = models
    first, _ = complete(m)
    for operation in (
        lambda: m.service.read_conversation(m.actor, first.conversation_id),
        lambda: m.service.read_run(m.actor, first.id),
        lambda: m.service.submit(m.actor, request(m, "Other user", first)),
    ):
        with pytest.raises(DomainError) as denied:
            operation()
        assert denied.value.status == 404
    assert not m.service.conversations(m.actor).items
    assert not m.service.workspace(m.actor).conversations
    for fields in (
        {"conversation_id": first.conversation_id},
        {"expected_version": 1},
        {"history": []},
    ):
        with pytest.raises(ValidationError):
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Question",
                **fields,
            )


def test_key_rotation_keeps_context_but_model_change_requires_new_conversation(models):
    m = models
    first, _ = complete(m)
    changed = m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={"expected_version": 1, "credential": SecretStr("rotated-fixture-key")}
        ),
    )
    second, execution = complete(m, previous=first)
    assert execution.credential.get_secret_value() == "rotated-fixture-key" and execution.history
    m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={
                "expected_version": changed.version,
                "credential": None,
                "configuration": m.request.configuration.model_copy(
                    update={"model": "other-model"}
                ),
            }
        ),
    )
    assert not m.service.read_conversation(m.member_actor, first.conversation_id).can_continue
    with pytest.raises(DomainError, match="different model"):
        m.service.submit(m.member_actor, request(m, "Continue", second))
    fresh, execution = complete(m)
    assert fresh.conversation_id != first.conversation_id and not execution.history


def test_recovery_and_cancel_keep_questions_visible_without_fake_assistant_context(models):
    m = models
    first, _ = complete(m)
    interrupted, _ = m.service.submit(m.member_actor, request(m, "Interrupted question", first))
    m.service.claim(m.member_actor, interrupted.id)
    assert m.service.recover() == 1
    stopped, _ = m.service.submit(m.member_actor, request(m, "Cancelled question", interrupted))
    m.service.cancel(m.member_actor, stopped.id)
    fourth, execution = complete(m, previous=stopped)
    assert execution.run.context_turns == 1 and len(execution.history) == 2
    view = m.service.read_conversation(m.member_actor, first.conversation_id)
    assert [v.state for v in view.runs] == ["completed", "interrupted", "cancelled", "completed"]
    assert fourth.turn_index == 4
    command.downgrade(Config("alembic.ini"), "0068")
    with pytest.raises(RuntimeError, match="conversation history"):
        command.downgrade(Config("alembic.ini"), "0067")
    with m.service.sessions() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0068"
    command.upgrade(Config("alembic.ini"), "head")


def test_context_is_trimmed_in_complete_pairs_and_history_is_paginated_without_losing_turns(models):
    m = models
    last = None
    for index in range(20):
        last, _ = complete(m, previous=last, prompt=f"Question {index}")
    next_run, _ = m.service.submit(m.member_actor, request(m, "Continue", last))
    execution = m.service.claim(m.member_actor, next_run.id)
    assert execution.run.context_turns == 16 and execution.run.context_omitted == 4
    assert execution.history[0].text == "Question 4"
    seen = []
    before = None
    while True:
        page = m.service.read_conversation(m.member_actor, last.conversation_id, before_turn=before)
        seen.extend(v.turn_index for v in page.runs)
        before = page.before_turn
        if before is None:
            break
    assert sorted(seen) == list(range(1, 22))
    m.service.finish_run(m.member_actor, next_run.id, expected_owner=m.member, answer="界" * 65536)
    after, _ = m.service.submit(m.member_actor, request(m, "After large answer", next_run))
    execution = m.service.claim(m.member_actor, after.id)
    assert execution.run.context_turns == 0 and execution.run.context_omitted == 21
    assert not execution.history


@pytest.mark.parametrize("protocol", ["chat_completions", "openai_responses", "anthropic_messages"])
def test_each_protocol_receives_prior_completed_text_and_current_read_tools(models, protocol):
    m = models
    if protocol != "chat_completions":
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
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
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
                    "content": [{"type": "text", "text": "First answer"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 3},
                },
            )
        return httpx.Response(200, json=chat("First answer"))

    async def run(runner):
        first, _ = m.service.submit(m.member_actor, request(m, "The marker is amber."))
        runner.launch(m.member_actor, m.member, first.id)
        await runner._tasks[first.id]
        second, _ = m.service.submit(m.member_actor, request(m, "Repeat the marker.", first))
        runner.launch(m.member_actor, m.member, second.id)
        await runner._tasks[second.id]
        return m.service.read_run(m.member_actor, second.id)

    saved = asyncio.run(execute(m, run, respond))
    assert saved.state == "completed" and saved.context_turns == 1 and len(bodies) == 2
    encoded = json.dumps(bodies[1])
    assert "The marker is amber." in encoded and "Repeat the marker." in encoded
    assert "Earlier messages are conversation context" in encoded
    assert "response_output" not in encoded and "previous_response_id" not in encoded


def test_conversation_list_cursor_covers_ties_and_legacy_runs_remain_separate(models):
    m = models
    for _ in range(21):
        complete(m)
    first = m.service.conversations(m.member_actor)
    second = m.service.conversations(m.member_actor, before=first.before, before_id=first.before_id)
    assert len(first.items) == 20 and len(second.items) == 1 and second.before is None
    assert not {v.id for v in first.items} & {v.id for v in second.items}
    with m.service.sessions.begin() as db:
        row = db.scalar(select(ModelRunRow).order_by(ModelRunRow.id))
        row.conversation_id = None
        row.turn_index = None
        legacy_id = row.id
    assert str(m.service.workspace(m.member_actor).recent_runs[0].id) == legacy_id


@pytest.mark.parametrize(
    "limits",
    (DialogueLimits(), DialogueLimits(max_tokens=1000), DialogueLimits(max_cost_usd="0.1")),
)
def test_concurrent_same_version_accepts_one_turn_and_duplicate_request_has_one_identity(
    models, settings, limits
):
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL conversation locking")
    m = models
    first, _ = m.service.submit(
        m.member_actor,
        request(m).model_copy(update={"dialogue_limits": limits}),
    )
    m.service.claim(m.member_actor, first.id)
    m.service.finish_run(m.member_actor, first.id, expected_owner=m.member, answer="First answer")
    queries = [request(m, "Concurrent A", first), request(m, "Concurrent B", first)]

    def submit(query):
        try:
            return m.service.submit(m.member_actor, query)
        except DomainError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, queries))
    accepted = [value for value in results if isinstance(value, tuple)]
    assert (
        len(accepted) == 1
        and sum(isinstance(value, DomainError) and value.status == 409 for value in results) == 1
    )
    run = accepted[0][0]
    m.service.cancel(m.member_actor, run.id)
    third = request(m, "Duplicate third turn", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        duplicates = list(pool.map(submit, [third, third]))
    assert all(isinstance(value, tuple) for value in duplicates)
    assert len({value[0].id for value in duplicates}) == 1
    assert sum(value[1] for value in duplicates) == 1
    with m.service.sessions() as db:
        conversation = db.get(ModelConversationRow, str(first.conversation_id))
        assert conversation.version == 3
