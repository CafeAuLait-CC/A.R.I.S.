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
from aris.interfaces.reservations.schemas import (
    LabeledReservationBookingPreview,
    LabeledReservationChangePreview,
)
from aris.modules.nova.reservation_schemas import CreateReservation, ShortenReservation

ReservationPreview = LabeledReservationChangePreview | LabeledReservationBookingPreview


class ModelReservationSuggestion(ModelContract):
    evidence_id: UUID
    operation: Literal["cancel", "release", "create", "extend", "shorten"]
    expires_at: AwareDatetime


class ModelReservationHandoff(ModelContract):
    proposal: ReservationPreview


def captured_proposals(
    run: ModelRunView,
) -> tuple[tuple[ModelReservationSuggestion, ReservationPreview], ...]:
    if run.state != "completed" or run.purpose not in {"resources", "nova"}:
        return ()
    result = []
    for source in run.evidence:
        if source.facts is None:
            continue
        try:
            proposal: ReservationPreview
            if source.tool == "nova.reservations.change_preview":
                proposal = LabeledReservationChangePreview.model_validate(source.facts)
            elif source.tool in {
                "nova.reservations.create_preview",
                "nova.reservations.extend_preview",
            }:
                proposal = LabeledReservationBookingPreview.model_validate(source.facts)
                if (
                    source.tool != "nova.reservations." + proposal.proposal.operation + "_preview"
                    or proposal.proposal.assessment.code != "AVAILABLE"
                ):
                    continue
            else:
                continue
        except ValidationError:
            continue
        expires = min(source.read_at, proposal.proposal.generated_at) + timedelta(minutes=5)
        if isinstance(proposal.proposal.parameters, ShortenReservation):
            expires = min(expires, proposal.proposal.parameters.new_end_at)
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
    if isinstance(original, LabeledReservationBookingPreview):
        parameters = original.proposal.parameters
        arguments = parameters.model_dump(mode="json")
        if not isinstance(parameters, CreateReservation):
            arguments.pop("reason")
        call = ReadToolCall(
            name="nova.reservations." + suggestion.operation + "_preview", arguments=arguments
        )
    else:
        call = ReadToolCall(
            name="nova.reservations.change_preview",
            arguments={
                "reservation_id": str(original.proposal.reservation.id),
                "operation": suggestion.operation,
                **(
                    {"new_end_at": original.proposal.parameters.new_end_at.isoformat()}
                    if isinstance(original.proposal.parameters, ShortenReservation)
                    else {}
                ),
            },
        )
    result = tools.open_session("nova", actor, max_calls=1).invoke(call)
    current: ReservationPreview = (
        LabeledReservationBookingPreview.model_validate(result.facts)
        if isinstance(original, LabeledReservationBookingPreview)
        else LabeledReservationChangePreview.model_validate(result.facts)
    )
    unexpired()
    if (
        current.proposal.command != original.proposal.command
        or current.proposal.parameters != original.proposal.parameters
        or current.resource_label != original.resource_label
        or (
            isinstance(current, LabeledReservationBookingPreview)
            and current.proposal.assessment.code != "AVAILABLE"
        )
    ):
        raise DomainError("MODEL_PROPOSAL_CHANGED", "The reservation changed; ask again", 409)
    return ModelReservationHandoff(proposal=current)
