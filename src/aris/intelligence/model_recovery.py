"""Explicit recovery selects an immutable failed cutoff; it never launches another request."""

from uuid import UUID

from aris.core.contracts import DomainError
from aris.intelligence.model_evidence import ModelParentReference, ModelRunDetails
from aris.intelligence.model_repo import ModelRepository


def require_failed_source(
    repo: ModelRepository, owner: UUID, run_id: UUID, conversation_id: UUID, turn: int
) -> None:
    source = repo.run(owner, run_id)
    if (
        source is None
        or source.conversation_id != str(conversation_id)
        or source.turn_index != turn
        or source.state not in {"failed", "interrupted"}
        or source.answer
        or source.finished_at is None
    ):
        raise DomainError("MODEL_CONVERSATION_CHANGED", "The failed question is unavailable", 409)


def recovery_parent(repo: ModelRepository, owner: UUID, run_id: UUID) -> ModelRunDetails:
    failed = repo.run(owner, run_id)
    if failed is None or failed.conversation_id is None or failed.turn_index is None:
        raise DomainError("NOT_FOUND", "Failed question was not found", 404)
    identifier = UUID(failed.conversation_id)
    source = repo.conversation(owner, identifier, lock=True)
    if source is None or source.version != failed.turn_index:
        raise DomainError("MODEL_CONVERSATION_CHANGED", "Reload the latest failed question", 409)
    require_failed_source(repo, owner, run_id, identifier, failed.turn_index)
    details = ModelRunDetails.model_validate_json(failed.result_details)
    if details.role_dialogue is not None:
        raise DomainError(
            "MODEL_CONVERSATION_CHANGED",
            "Start a new question instead of branching a finite role explanation",
            409,
        )
    parent = details.parent
    depth = parent.depth + 1 if parent else 1
    if depth > 8:
        raise DomainError("MODEL_CONVERSATION_CHANGED", "Branch depth reached", 409)
    total = repo.completed_count(owner, identifier, failed.turn_index)
    return ModelRunDetails(
        node_report_scopes=details.node_report_scopes,
        purpose=details.purpose,
        parent=ModelParentReference(
            conversation_id=identifier,
            through_turn=failed.turn_index,
            history_turns=total + (parent.history_turns if parent else 0),
            depth=depth,
            model_change_confirmed=True,
            failed_run_id=run_id,
        ),
    )
