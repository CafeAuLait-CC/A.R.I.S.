"""Administrator status projection; never a cleanup action or worker health assertion."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.modules.lyra.retention_progress_schemas import RetentionMaintenanceGroup
from aris.modules.lyra.week_retention_work_schemas import (
    RETRYABLE_RETENTION_REASONS,
    RetentionStatusBinding,
    WorkStage,
    WorkState,
)
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive


class RetentionJobView(AccessContract):
    work_id: UUID
    report_id: UUID
    attempts: int = Field(ge=0)
    week: date
    state: WorkState
    stage: WorkStage
    updated_at: AwareDatetime
    next_due_at: AwareDatetime | None
    reason: str | None
    proof_days_completed: int | None = Field(default=None, ge=0, le=7)
    detail_days_retired: int | None = Field(default=None, ge=0, le=7)
    can_retry: bool = False
    maintenance: tuple[RetentionMaintenanceGroup, ...] = Field(default=(), max_length=3)


class RetentionStorageView(AccessContract):
    retained_payloads: str = Field(pattern=r"^(0|[1-9][0-9]{0,18})$")
    retired_payloads: str = Field(pattern=r"^(0|[1-9][0-9]{0,18})$")
    earliest_observed_at: AwareDatetime | None
    latest_observed_at: AwareDatetime | None


class RetentionStatusView(AccessContract):
    node_id: str
    state: Literal["available", "unavailable"]
    automatic_configured: bool
    read_at: AwareDatetime
    jobs: tuple[RetentionJobView, ...] = Field(default=(), max_length=8)
    storage: RetentionStorageView | None = None


class RetentionStatusReader:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        bindings: tuple[RetentionStatusBinding, ...],
        *,
        clock: Callable[[], datetime] | None = None,
        retry_enabled: bool = False,
    ) -> None:
        if len({item.source.node_id for item in bindings}) != len(bindings):
            raise ValueError("Retention status requires one binding per node")
        self.bindings = {item.source.node_id: item for item in bindings}
        self.sessions, self.clock = sessions, clock or (lambda: datetime.now(UTC))
        self.archive = VegaUsageArchive(sessions)
        self.retry_enabled = retry_enabled

    def _storage(self, source: UsageArchiveHeadQuery) -> RetentionStorageView | None:
        try:
            saved = self.archive.retention_storage(source)
        except DomainError:
            return None
        return RetentionStorageView(
            retained_payloads=str(saved.retained_payloads),
            retired_payloads=str(saved.retired_payloads),
            earliest_observed_at=saved.earliest_observed_at,
            latest_observed_at=saved.latest_observed_at,
        )

    def read(self, node_id: str) -> RetentionStatusView | None:
        binding = self.bindings.get(node_id)
        if binding is None:
            return None
        base = RetentionStatusView(
            node_id=node_id,
            state="available",
            automatic_configured=binding.automatic_configured,
            read_at=self.clock(),
        )
        try:
            work = WeekRetentionWorkService(self.sessions, binding.plan_ids, clock=self.clock)
            progress = work.recent_progress()
            rows = tuple(item.work for item in progress)
            maintenance = {item.work.request.id: item.maintenance for item in progress}
            if any(row.request.source != binding.source for row in rows):
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Retention source binding differs", 503)
            return base.model_copy(
                update={
                    "jobs": tuple(
                        RetentionJobView(
                            work_id=row.request.id,
                            report_id=uuid5(row.request.plan_id, row.request.week.isoformat()),
                            attempts=row.attempts,
                            week=row.request.week,
                            state=row.state,
                            stage=row.stage,
                            updated_at=row.updated_at,
                            next_due_at=row.available_at,
                            reason=row.reason,
                            maintenance=maintenance[row.request.id],
                            can_retry=self.retry_enabled
                            and row.state == "failed"
                            and row.reason in RETRYABLE_RETENTION_REASONS,
                            proof_days_completed=cursor
                            if type(cursor := row.detail.get("proof_day_index")) is int
                            and 0 <= cursor <= 7
                            else None,
                            detail_days_retired=index
                            if type(index := row.detail.get("detail_day_index")) is int
                            and 0 <= index <= 7
                            else None,
                        )
                        for row in rows
                    ),
                    "storage": self._storage(binding.source),
                }
            )
        except DomainError as error:
            if error.status < 500:
                raise
            return base.model_copy(update={"state": "unavailable"})
