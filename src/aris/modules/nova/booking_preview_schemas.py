"""Read proposals bind parameters, not consent or final admission."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.nova.availability_schemas import AvailabilityContract, AvailabilityResult
from aris.modules.nova.reservation_schemas import (
    CreateReservation,
    ExtendReservation,
    ReservationView,
)


class PreviewReservationExtension(AvailabilityContract):
    reservation_id: UUID
    expected_version: int = Field(ge=1, strict=True)
    new_end_at: AwareDatetime


class ReservationBookingPreview(AvailabilityContract):
    operation: Literal["create", "extend"]
    command: Literal["reservation.create", "reservation.extend"]
    parameters: CreateReservation | ExtendReservation
    assessment: AvailabilityResult
    reservation: ReservationView | None = None
    generated_at: AwareDatetime
    requires_confirmation: Literal[True] = True
    final_admission_required: Literal[True] = True

    @model_validator(mode="after")
    def coherent_target(self) -> "ReservationBookingPreview":
        params, view, query = self.parameters, self.reservation, self.assessment.query
        if self.command != "reservation." + self.operation:
            raise ValueError("Preview command differs from operation")
        if self.generated_at != self.assessment.generated_at:
            raise ValueError("Preview time differs from assessment")
        if self.operation == "create":
            if (
                not isinstance(params, CreateReservation)
                or view is not None
                or (
                    params.gpu_uuid != query.gpu_uuid
                    or params.start_at != query.start_at
                    or params.end_at != query.end_at
                )
            ):
                raise ValueError("Creation preview differs from its window")
        elif (
            not isinstance(params, ExtendReservation)
            or view is None
            or (
                params.reservation_id != view.id
                or params.expected_version != view.version
                or query.gpu_uuid != view.gpu_uuid
                or query.start_at != view.end_at
                or query.end_at != params.new_end_at
                or params.new_end_at <= view.end_at
            )
        ):
            raise ValueError("Extension preview differs from its current reservation")
        return self
