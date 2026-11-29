"""Administrator-only bounded reservation records, separate from personal history."""

from uuid import UUID

from pydantic import AwareDatetime, Field

from aris.modules.nova.availability_schemas import AvailabilityContract
from aris.modules.nova.reservation_schemas import MineCursor, ReservationView
from aris.modules.vega.target_schemas import GpuInventoryLabel

ADMIN_RESERVATION_PERMISSIONS = (
    "reservation.view_all",
    "reservation.cancel_any",
    "reservation.release_any",
)


class AdministrativeReservationQuery(AvailabilityContract):
    node_id: str = Field(min_length=1, max_length=128)
    upcoming_only: bool = Field(default=True, strict=True)
    limit: int = Field(default=20, ge=1, le=20, strict=True)
    cursor: MineCursor | None = None


class AdministrativeReservationItem(AvailabilityContract):
    owner_id: UUID
    owner_name: str
    reservation: ReservationView
    device: GpuInventoryLabel
    can_cancel: bool
    can_release: bool
    maintenance_conflict: bool | None


class AdministrativeReservationPage(AvailabilityContract):
    node_id: str
    boundary_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    generated_at: AwareDatetime
    items: tuple[AdministrativeReservationItem, ...] = Field(max_length=20)
    next_cursor: MineCursor | None
