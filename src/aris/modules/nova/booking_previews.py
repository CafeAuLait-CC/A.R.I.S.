"""Current owner read proposals. Core confirmation remains the only write entry."""

from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.nova.availability_schemas import AvailabilityQuery, AvailabilityResult
from aris.modules.nova.booking_preview_schemas import (
    PreviewReservationExtension,
    ReservationBookingPreview,
)
from aris.modules.nova.reservation_schemas import CreateReservation, ExtendReservation
from aris.modules.nova.reservation_service import ReservationService


class ReservationBookingPreviews:
    def __init__(self, reservations: ReservationService) -> None:
        self.reservations = reservations

    def _window(
        self, session: Session, actor: ActorContext, query: AvailabilityQuery, *, extension: bool
    ) -> AvailabilityResult:
        service = self.reservations
        scope = service.target_scope(session, query.gpu_uuid)
        permission = "reservation.extend" if extension else "reservation.create"
        request = AccessRequest(user_id=actor.actor_id, permission=permission, scope=scope)
        service.access.require_in_transaction(session, request)
        assessment = service.availability.assess_in_transaction(
            session, query, actor_id=actor.actor_id
        )
        if assessment.resource is not None and assessment.resource.node_id != scope.id:
            raise DomainError("PERMISSION_DENIED", "Preview target scope changed", 403)
        # Current access is checked after resource reads, in the same transaction.
        service.access.require_in_transaction(session, request)
        return assessment

    def create_in_transaction(
        self, session: Session, actor: ActorContext, request: CreateReservation
    ) -> ReservationBookingPreview:
        request = CreateReservation.model_validate(request.model_dump(mode="json"))
        assessment = self._window(
            session,
            actor,
            AvailabilityQuery(**request.model_dump(exclude={"purpose"})),
            extension=False,
        )
        return ReservationBookingPreview(
            operation="create",
            command="reservation.create",
            parameters=request,
            assessment=assessment,
            generated_at=assessment.generated_at,
        )

    def extend_in_transaction(
        self, session: Session, actor: ActorContext, request: PreviewReservationExtension
    ) -> ReservationBookingPreview:
        request = PreviewReservationExtension.model_validate(request.model_dump(mode="json"))
        service = self.reservations
        view = service.owned_in_transaction(session, actor, request.reservation_id)
        access = AccessRequest(
            user_id=actor.actor_id,
            permission="reservation.extend_own",
            scope=AccessScope(type="global", id="*"),
        )
        service.access.require_in_transaction(session, access)
        if view.version is None or view.version != request.expected_version:
            raise DomainError("CONFLICT", "RESERVATION_VERSION_CHANGED", 409)
        if view.status not in {"confirmed", "active"}:
            raise DomainError("CONFLICT", "RESERVATION_NOT_EXTENDABLE", 409)
        if request.new_end_at < view.end_at:
            raise DomainError(
                "RESERVATION_END_EARLIER", "Use a shortening preview for an earlier end", 422
            )
        if request.new_end_at == view.end_at:
            raise DomainError("VALIDATION_ERROR", "Extension must increase the end time", 422)
        assessment = self._window(
            session,
            actor,
            AvailabilityQuery(
                gpu_uuid=view.gpu_uuid, start_at=view.end_at, end_at=request.new_end_at
            ),
            extension=True,
        )
        if assessment.generated_at >= view.end_at:
            raise DomainError("CONFLICT", "RESERVATION_ALREADY_ENDED", 409)
        rules = assessment.rules_snapshot
        if (
            rules is not None
            and (request.new_end_at - view.start_at).total_seconds() > rules.max_duration_seconds
        ):
            raise DomainError("POLICY_REJECTED", "TOTAL_WINDOW_TOO_LONG", 409)
        current = service.owned_in_transaction(session, actor, request.reservation_id)
        if current != view:
            raise DomainError("CONFLICT", "RESERVATION_VERSION_CHANGED", 409)
        service.access.require_in_transaction(session, access)
        return ReservationBookingPreview(
            operation="extend",
            command="reservation.extend",
            parameters=ExtendReservation(
                **request.model_dump(), reason="Owner-requested extension via Aris proposal."
            ),
            reservation=view,
            assessment=assessment,
            generated_at=assessment.generated_at,
        )
