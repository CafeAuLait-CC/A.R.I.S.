"""A booking suggestion binds reviewed parameters without granting reservation rights."""

from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.interfaces.reservations.schemas import LabeledReservationBookingPreview
from aris.modules.nova.reservation_schemas import CreateReservation
from aris.plugins.handoff_schemas import WorkflowHandoffSource


class WorkflowBookingGrant(AccessContract):
    purpose: Literal["workflow_booking_creation_v1"] = "workflow_booking_creation_v1"
    namespace: IdentityNamespace
    owner_id: UUID
    source: WorkflowHandoffSource
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    reservation: CreateReservation = Field(repr=False)
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def bounded(self) -> "WorkflowBookingGrant":
        if not (
            self.issued_at < self.expires_at <= self.issued_at + timedelta(minutes=5)
            and self.expires_at <= self.reservation.start_at
        ):
            raise ValueError("A workflow booking draft must expire before its reservation starts")
        return self


class WorkflowBookingProposal(AccessContract):
    command: Literal["plugin.create_reservation"] = "plugin.create_reservation"
    token: str = Field(min_length=32, max_length=16384, repr=False)
    expires_at: AwareDatetime
    preview: LabeledReservationBookingPreview

    @model_validator(mode="after")
    def available_creation(self) -> "WorkflowBookingProposal":
        proposal = self.preview.proposal
        if (
            proposal.operation != "create"
            or not isinstance(proposal.parameters, CreateReservation)
            or proposal.assessment.code != "AVAILABLE"
            or self.preview.resource_label is None
        ):
            raise ValueError("Only an available, labeled creation preview can be handed off")
        return self


class ConfirmWorkflowBooking(AccessContract):
    token: str = Field(min_length=32, max_length=16384, repr=False)
