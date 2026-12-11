"""Week view of reservations on the caller's devices, with private details omitted."""

from datetime import date, timedelta
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator
from sqlalchemy.orm import Session

from aris.core.contracts import Contract, DomainError
from aris.core.time import calendar_boundaries
from aris.modules.nova.repo import ReservationRepository
from aris.modules.nova.schemas import ReservationWindow
from aris.modules.vega.target_schemas import NodeGpuInventoryQuery, NodeGpuLabelQuery
from aris.modules.vega.target_service import VegaTargetService


class ReservationWeekQuery(Contract):
    node_id: str = Field(min_length=1, max_length=128)
    monday: date

    @field_validator("monday")
    @classmethod
    def valid_week(cls, value: date) -> date:
        if value.weekday() != 0 or not 1970 <= value.year <= 9998:
            raise ValueError("Select a calendar week starting on Monday")
        return value


class CalendarBooking(ReservationWindow):
    gpu_index: int
    mine: bool


class ReservationWeek(Contract):
    node_id: str
    monday: date
    timezone: str
    day_boundaries: tuple[AwareDatetime, ...] = Field(min_length=8, max_length=8)
    gpu_indices: tuple[int, ...] = Field(max_length=100)
    includes_other_bookings: bool
    bookings: tuple[CalendarBooking, ...]
    truncated: bool


def read_reservation_week(
    db: Session,
    targets: VegaTargetService,
    query: ReservationWeekQuery,
    owner: UUID,
    *,
    timezone: str,
    include_others: bool,
    include_inventory: bool,
) -> ReservationWeek:
    bounds = calendar_boundaries(query.monday, query.monday + timedelta(days=6), timezone)
    catalog = targets.node_labels_in_transaction(db, NodeGpuLabelQuery(node_id=query.node_id))
    if catalog.truncated:
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Device list is incomplete", 503)
    devices = {item.gpu_uuid: item.index for item in catalog.labels}
    limit = 256
    rows = ReservationRepository(db).calendar_bookings(
        tuple(devices), owner, bounds[0], bounds[-1], include_others=include_others, limit=limit + 1
    )
    visible = rows[:limit]
    # Keep a removed GPU's last-known index only for weeks with a visible booking on it.
    indices = {devices[row[0]] for row in visible}
    if include_inventory:
        inventory = targets.node_inventory_in_transaction(
            db, NodeGpuInventoryQuery(node_id=query.node_id)
        )
        if inventory:
            if not set(inventory.gpu_uuids).issubset(devices):
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Device list changed; retry", 503)
            indices.update(devices[gpu] for gpu in inventory.gpu_uuids)
    return ReservationWeek(
        node_id=query.node_id,
        monday=query.monday,
        timezone=timezone,
        day_boundaries=bounds,
        gpu_indices=tuple(sorted(indices)),
        includes_other_bookings=include_others,
        bookings=tuple(
            CalendarBooking(gpu_index=devices[gpu], start_at=start, end_at=end, mine=mine)
            for gpu, start, end, mine in visible
        ),
        truncated=len(rows) > limit,
    )
