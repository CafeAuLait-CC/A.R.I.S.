"""Only captured Nova read proposals can open the existing human confirmation flow."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, ValidationError

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolCall
from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_workspace_schemas import ModelRunView
from aris.interfaces.reservations.schemas import LabeledReservationChangePreview


class ModelReservationSuggestion(ModelContract):
    evidence_id: UUID
    operation: Literal["cancel", "release"]
    expires_at: AwareDatetime


class ModelReservationHandoff(ModelContract):
    proposal: LabeledReservationChangePreview


def captured_proposals(
    run: ModelRunView,
) -> tuple[tuple[ModelReservationSuggestion, LabeledReservationChangePreview], ...]:
    if run.state != "completed" or run.purpose != "resources":
        return ()
    result = []
    for source in run.evidence:
        if source.tool != "nova.reservations.change_preview" or source.facts is None:
            continue
        try:
            proposal = LabeledReservationChangePreview.model_validate(source.facts)
        except ValidationError:
            continue
        expires = min(source.read_at, proposal.proposal.generated_at) + timedelta(minutes=5)
        result.append(
            (
                ModelReservationSuggestion(
                    evidence_id=source.id,
                    operation=proposal.proposal.operation,
                    expires_at=expires,
                ),
                proposal,
            )
        )
    return tuple(result)


def recheck_proposal(
    run: ModelRunView,
    evidence_id: UUID,
    actor: ExternalCommandActor,
    tools: FunctionalReadRuntime,
    clock: Callable[[], datetime],
) -> ModelReservationHandoff:
    captured = next(
        (item for item in captured_proposals(run) if item[0].evidence_id == evidence_id), None
    )
    if captured is None:
        raise DomainError("NOT_FOUND", "Reservation suggestion was not found", 404)
    suggestion, original = captured

    def unexpired() -> None:
        now = clock()
        if now >= suggestion.expires_at or now < original.proposal.generated_at:
            raise DomainError("MODEL_PROPOSAL_EXPIRED", "This suggestion expired; ask again", 409)

    unexpired()
    result = tools.open_session("nova", actor, max_calls=1).invoke(
        ReadToolCall(
            name="nova.reservations.change_preview",
            arguments={
                "reservation_id": str(original.proposal.reservation.id),
                "operation": suggestion.operation,
            },
        )
    )
    current = LabeledReservationChangePreview.model_validate(result.facts)
    unexpired()
    if (
        current.proposal.command != original.proposal.command
        or current.proposal.parameters != original.proposal.parameters
        or current.proposal.reservation.id != original.proposal.reservation.id
        or current.proposal.reservation.version != original.proposal.reservation.version
    ):
        raise DomainError("MODEL_PROPOSAL_CHANGED", "The reservation changed; ask again", 409)
    return ModelReservationHandoff(proposal=current)
