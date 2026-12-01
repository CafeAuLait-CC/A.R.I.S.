"""Bounded text-only history across immutable owner-scoped branch cutoffs."""

from dataclasses import dataclass
from uuid import UUID

from aris.core.contracts import DomainError
from aris.intelligence.model_evidence import ModelParentReference, ModelRunDetails
from aris.intelligence.model_repo import ModelRepository
from aris.intelligence.model_schemas import ModelMessage


@dataclass(frozen=True)
class ConversationContext:
    messages: tuple[ModelMessage, ...]
    turns: int
    omitted: int


def context_history(
    repo: ModelRepository,
    owner: UUID,
    identifier: UUID,
    turn: int,
    parent: ModelParentReference | None,
) -> ConversationContext:
    completed, own_total = repo.completed_context(owner, identifier, turn)
    total = own_total + (parent.history_turns if parent else 0)
    pairs: list[tuple[ModelMessage, ModelMessage]] = []
    size = 0
    seen = {identifier}
    while True:
        for previous in completed:
            pair = (
                ModelMessage(role="user", text=previous.prompt),
                ModelMessage(role="assistant", text=previous.answer),
            )
            count = sum(len(message.model_dump_json().encode()) for message in pair)
            if size + count > 131072 or len(pairs) >= 16:
                return ConversationContext(
                    tuple(m for p in reversed(pairs) for m in p), len(pairs), total - len(pairs)
                )
            pairs.append(pair)
            size += count
        if parent is None or len(pairs) >= 16:
            break
        if parent.conversation_id in seen or len(seen) > 8:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Conversation ancestry is unavailable", 503)
        seen.add(parent.conversation_id)
        if parent.failed_run_id is not None:
            # Local import avoids making the repository/evidence contracts depend on recovery.
            from aris.intelligence.model_recovery import require_failed_source

            require_failed_source(
                repo, owner, parent.failed_run_id, parent.conversation_id, parent.through_turn
            )
        raw = repo.conversation_details(owner, parent.conversation_id)
        if raw is None:
            raise DomainError("NOT_FOUND", "Source conversation was not found", 404)
        source = ModelRunDetails.model_validate_json(raw)
        if parent.depth != (source.parent.depth + 1 if source.parent else 1):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Conversation ancestry differs", 503)
        completed, source_total = repo.completed_context(
            owner, parent.conversation_id, parent.through_turn + 1
        )
        if parent.history_turns != source_total + (
            source.parent.history_turns if source.parent else 0
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Conversation history differs", 503)
        parent = source.parent
    return ConversationContext(
        tuple(m for p in reversed(pairs) for m in p), len(pairs), total - len(pairs)
    )
