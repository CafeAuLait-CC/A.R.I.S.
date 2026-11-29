"""Explicit known maintenance ranges; missing facts never mean no maintenance."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.scheduler.schemas import canonical
from aris.modules.nova.availability_schemas import (
    AvailabilityContract,
    AvailabilityWindow,
    MaintenanceCoverage,
)
from aris.modules.nova.coverage_schedule_schemas import schedule_fingerprint

MAINTENANCE_PERMISSION = "reservation.manage_maintenance"
MAX_CALENDAR_GPUS = 16
MAX_CALENDAR_WINDOWS = 32


class MaintenanceReference(AvailabilityContract):
    revision: int = Field(ge=0)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class MaintenanceTarget(AvailabilityContract):
    gpu_uuid: str = Field(min_length=1, max_length=128)
    expected: MaintenanceReference


class PublishMaintenanceCalendar(AvailabilityContract):
    node_id: str = Field(min_length=1, max_length=128)
    targets: tuple[MaintenanceTarget, ...] = Field(min_length=1, max_length=MAX_CALENDAR_GPUS)
    coverage: AvailabilityWindow
    windows: tuple[AvailabilityWindow, ...] = Field(max_length=MAX_CALENDAR_WINDOWS)
    confirmed_review: Literal[True]

    @model_validator(mode="after")
    def distinct_complete_windows(self) -> "PublishMaintenanceCalendar":
        if len(set(t.gpu_uuid for t in self.targets)) != len(self.targets):
            raise ValueError("Each maintenance GPU must occur once")
        previous: datetime | None = None
        for value in self.windows:
            if (
                value.start_at < self.coverage.start_at
                or value.end_at > self.coverage.end_at
                or (previous is not None and value.start_at < previous)
            ):
                raise ValueError("Maintenance windows must be ordered, separate and within range")
            previous = value.end_at
        return self


class StoredMaintenanceCalendar(AvailabilityContract):
    id: UUID
    namespace: IdentityNamespace
    node_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(gt=0)
    previous_id: UUID | None
    published_by: UUID
    command_id: UUID
    published_at: AwareDatetime
    snapshot: MaintenanceCoverage

    @model_validator(mode="after")
    def previous_revision(self) -> "StoredMaintenanceCalendar":
        if (self.revision == 1) != (self.previous_id is None):
            raise ValueError("Maintenance history must retain its previous revision")
        return self

    @property
    def fingerprint(self) -> str:
        return schedule_fingerprint("maintenance_calendar", canonical(self.model_dump(mode="json")))

    @property
    def reference(self) -> MaintenanceReference:
        return MaintenanceReference(revision=self.revision, fingerprint=self.fingerprint)


class MaintenanceDeviceView(AvailabilityContract):
    gpu_uuid: str
    index: int = Field(ge=0)
    model: str
    reference: MaintenanceReference
    source: Literal["configuration", "saved", "unknown"]
    snapshot: MaintenanceCoverage | None


class MaintenanceHistoryItem(AvailabilityContract):
    command_id: UUID
    published_at: AwareDatetime
    gpu_count: int = Field(ge=1, le=MAX_CALENDAR_GPUS)


class MaintenanceCalendarView(AvailabilityContract):
    node_id: str
    generated_at: AwareDatetime
    devices: tuple[MaintenanceDeviceView, ...] = Field(max_length=MAX_CALENDAR_GPUS)
    history: tuple[MaintenanceHistoryItem, ...] = Field(max_length=10)


def initial_maintenance_reference(
    namespace: IdentityNamespace, gpu_uuid: str, snapshot: MaintenanceCoverage | None
) -> MaintenanceReference:
    return MaintenanceReference(
        revision=0,
        fingerprint=schedule_fingerprint(
            "maintenance_initial",
            canonical(
                {
                    "namespace": namespace.model_dump(),
                    "gpu_uuid": gpu_uuid,
                    "snapshot": snapshot.model_dump(mode="json") if snapshot else None,
                }
            ),
        ),
    )
