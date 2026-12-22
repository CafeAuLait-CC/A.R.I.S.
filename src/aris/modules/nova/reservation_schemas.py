from datetime import datetime
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import (
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from aris.core.time import utc
from aris.modules.nova.availability_schemas import (
    AvailabilityContract,
    AvailabilityQuery,
    AvailabilityResult,
    MaintenanceCoverage,
)
from aris.modules.nova.owner_concurrency import OwnerConcurrencyEvidence
from aris.modules.nova.quota_admission_schemas import FormalQuotaAdmissionEvidence
from aris.modules.nova.schemas import ReservationStatus


class CreateReservation(AvailabilityQuery):
    purpose: str = Field(min_length=1, max_length=256)

    @field_validator("purpose")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reservation purpose must not be blank")
        return value.strip()


class ReservationView(AvailabilityContract):
    id: UUID
    gpu_uuid: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    status: ReservationStatus
    purpose: str
    policy_version: str | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    version: int | None = Field(ge=1)


class CreatedReservation(AvailabilityContract):
    reservation: ReservationView
    assessment_scope: Literal["basic_window"] = "basic_window"
    rules_fingerprint: str
    maintenance_fingerprint: str


class CreationEvidence(AvailabilityContract):
    reservation: ReservationView
    assessment_scope: Literal["basic_window"]
    command_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    assessment: AvailabilityResult
    maintenance_snapshot: MaintenanceCoverage
    maintenance_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    owner_concurrency: OwnerConcurrencyEvidence | None = None
    quota_admission: FormalQuotaAdmissionEvidence | None = None

    @model_serializer(mode="wrap")
    def optional_owner_limit(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = cast(dict[str, Any], handler(self))
        if self.owner_concurrency is None:
            data.pop("owner_concurrency", None)
        if self.quota_admission is None:
            data.pop("quota_admission", None)
        return data

    @model_validator(mode="after")
    def coherent_creation(self) -> "CreationEvidence":
        view, decision, known = self.reservation, self.assessment, self.maintenance_snapshot
        if (
            view.status != "confirmed"
            or view.version != 1
            or view.policy_version
            != (str(self.quota_admission.source_id) if self.quota_admission is not None else None)
            or decision.code != "AVAILABLE"
            or decision.resource is None
            or decision.resource.gpu_uuid != view.gpu_uuid
            or decision.query.gpu_uuid != view.gpu_uuid
            or decision.query.start_at != view.start_at
            or decision.query.end_at != view.end_at
            or decision.generated_at != view.updated_at
            or known.gpu_uuid != view.gpu_uuid
            or known.coverage.start_at > view.start_at
            or known.coverage.end_at < view.end_at
            or any(
                window.start_at < view.end_at and window.end_at > view.start_at
                for window in known.windows
            )
            or known.fingerprint != self.maintenance_fingerprint
            or (
                self.quota_admission is not None
                and (
                    self.quota_admission.query != decision.query
                    or self.quota_admission.node_id != decision.resource.node_id
                    or self.quota_admission.assessed_at < decision.generated_at
                    or (
                        self.owner_concurrency is not None
                        and self.quota_admission.owner_id != self.owner_concurrency.owner_id
                    )
                )
            )
            or (
                decision.rules_snapshot is not None
                and decision.rules_snapshot.max_concurrent_gpus
                != (self.owner_concurrency.maximum if self.owner_concurrency is not None else None)
            )
            or (
                self.owner_concurrency is not None
                and (
                    self.owner_concurrency.query != decision.query
                    or self.owner_concurrency.assessed_at != decision.generated_at
                )
            )
        ):
            raise ValueError("creation evidence does not match its reservation")
        return self


class OwnerReservationChange(AvailabilityContract):
    reservation_id: UUID
    expected_version: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=1, max_length=256)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reservation change reason must not be blank")
        return value.strip()


class CancelReservation(OwnerReservationChange):
    pass


class ReleaseReservation(OwnerReservationChange):
    pass


class ShortenReservation(OwnerReservationChange):
    new_end_at: AwareDatetime

    @field_validator("new_end_at")
    @classmethod
    def utc_end(cls, value: datetime) -> datetime:
        return utc(value)


class ShortenedReservation(AvailabilityContract):
    reservation: ReservationView
    previous_end_at: AwareDatetime


class OwnerReservationPreviewQuery(AvailabilityContract):
    reservation_id: UUID
    operation: Literal["cancel", "release", "shorten"]
    new_end_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def require_target(self) -> "OwnerReservationPreviewQuery":
        if (self.operation == "shorten") != (self.new_end_at is not None):
            raise ValueError("Only shortening requires a new end time")
        return self


class OwnerReservationChangePreview(AvailabilityContract):
    operation: Literal["cancel", "release", "shorten"]
    reservation: ReservationView
    command: Literal["reservation.cancel", "reservation.release", "reservation.shorten"]
    parameters: ShortenReservation | OwnerReservationChange
    generated_at: AwareDatetime
    requires_confirmation: Literal[True] = True

    @model_validator(mode="after")
    def current_target(self) -> "OwnerReservationChangePreview":
        if (
            self.command != "reservation." + self.operation
            or (self.operation == "shorten") != isinstance(self.parameters, ShortenReservation)
            or (
                isinstance(self.parameters, ShortenReservation)
                and not (
                    self.reservation.status in {"confirmed", "active"}
                    and max(self.generated_at, self.reservation.start_at)
                    < self.parameters.new_end_at
                    < self.reservation.end_at
                )
            )
            or self.parameters.reservation_id != self.reservation.id
            or self.parameters.expected_version != self.reservation.version
        ):
            raise ValueError("Reservation proposal must bind its current owner view and version")
        return self


class AdministrativeReservationChange(OwnerReservationChange):
    expected_owner_id: UUID
    boundary_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class AdministrativeReservationState(AvailabilityContract):
    id: UUID
    gpu_uuid: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    status: ReservationStatus
    version: int = Field(ge=1)
    updated_at: AwareDatetime


class AdministrativeReservationResult(AvailabilityContract):
    reservation: AdministrativeReservationState
    owner_id: UUID
    actor_id: UUID
    administrative: Literal[True] = True
    operation: Literal["cancel", "release"]
    effective_end_at: AwareDatetime | None = None


class ReleasedReservation(AvailabilityContract):
    reservation: ReservationView
    released_at: AwareDatetime
    effective_end_at: AwareDatetime


class ExtendReservation(OwnerReservationChange):
    new_end_at: AwareDatetime

    @field_validator("new_end_at")
    @classmethod
    def utc_end(cls, value: datetime) -> datetime:
        return utc(value)


class RescheduleReservation(OwnerReservationChange):
    new_start_at: AwareDatetime
    new_end_at: AwareDatetime

    @field_validator("new_start_at", "new_end_at")
    @classmethod
    def utc_time(cls, value: datetime) -> datetime:
        return utc(value)

    @model_validator(mode="after")
    def ordered(self) -> "RescheduleReservation":
        if self.new_start_at >= self.new_end_at:
            raise ValueError("Start must precede end")
        return self


class RescheduledReservation(AvailabilityContract):
    reservation: ReservationView
    previous_start_at: AwareDatetime
    previous_end_at: AwareDatetime
    assessment_scope: Literal["replacement_window"] = "replacement_window"
    rules_fingerprint: str
    maintenance_fingerprint: str


class ExtendedReservation(AvailabilityContract):
    reservation: ReservationView
    previous_end_at: AwareDatetime
    assessment_scope: Literal["extension_delta"] = "extension_delta"
    rules_fingerprint: str
    maintenance_fingerprint: str


class MineCursor(AvailabilityContract):
    created_at: AwareDatetime
    reservation_id: UUID

    @field_validator("created_at")
    @classmethod
    def utc_cursor(cls, value: datetime) -> datetime:
        return utc(value)


class UpcomingCursor(AvailabilityContract):
    start_at: AwareDatetime
    reservation_id: UUID

    @field_validator("start_at")
    @classmethod
    def utc_cursor(cls, value: datetime) -> datetime:
        return utc(value)


class MineQuery(AvailabilityContract):
    limit: int = Field(default=20, ge=1, le=50, strict=True)
    cursor: MineCursor | UpcomingCursor | None = None
    upcoming_only: bool = Field(default=False, strict=True)
    by_start: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def cursor_order(self) -> "MineQuery":
        if self.by_start and not self.upcoming_only:
            raise ValueError("Start order requires upcoming reservations")
        if self.cursor and self.by_start != isinstance(self.cursor, UpcomingCursor):
            raise ValueError("Reservation cursor does not match ordering")
        return self


class MineResult(AvailabilityContract):
    reservations: tuple[ReservationView, ...]
    next_cursor: MineCursor | UpcomingCursor | None
