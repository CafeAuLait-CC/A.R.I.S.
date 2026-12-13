"""Persisted follow-up task states are separate from the parent week's outcome."""

from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork

MaintenanceGroup = Literal["usage_details", "sampling_analysis", "processing_details"]


class RetentionMaintenanceGroup(IntervalContract):
    group: MaintenanceGroup
    total_tasks: int = Field(ge=1, le=6, strict=True)
    completed_tasks: int = Field(ge=0, le=6, strict=True)
    active_tasks: int = Field(ge=0, le=6, strict=True)
    waiting_tasks: int = Field(ge=0, le=6, strict=True)
    failed_tasks: int = Field(ge=0, le=6, strict=True)
    updated_at: AwareDatetime
    next_due_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def exact_saved_counts(self) -> "RetentionMaintenanceGroup":
        if self.total_tasks != (
            self.completed_tasks + self.active_tasks + self.waiting_tasks + self.failed_tasks
        ):
            raise ValueError("Persisted maintenance task counts differ")
        return self


class WeekRetentionProgress(IntervalContract):
    work: WeekRetentionWork
    maintenance: tuple[RetentionMaintenanceGroup, ...] = Field(default=(), max_length=3)
