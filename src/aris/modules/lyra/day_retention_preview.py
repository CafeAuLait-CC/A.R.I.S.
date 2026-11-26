"""Authorized, bounded age/storage review, with no deletion authority."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.schemas import ActorContext
from aris.core.time import utc
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.report_storage import (
    DailyReportStorageService,
    DailyStorageQuery,
    DailyStorageReference,
)
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


class DayRetentionReference(DailyStorageReference):
    day: date


class DayRetentionPreviewQuery(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128)
    timezone: str = Field(min_length=1, max_length=128)
    keep_completed_weeks: int = Field(ge=1, le=52, strict=True)
    days: tuple[DayRetentionReference, ...] = Field(min_length=1, max_length=7)

    @model_validator(mode="after")
    def valid_calendar(self) -> "DayRetentionPreviewQuery":
        ZoneInfo(self.timezone)
        if len({day.day for day in self.days}) != len(self.days):
            raise ValueError("Daily dates must be distinct")
        return self


class DayRetentionPreviewItem(IntervalContract):
    day: date
    snapshot_id: UUID
    state: Literal["within_retention", "review_required", "summary_missing", "intervals_missing"]
    interval_body_bytes: int | None = Field(ge=0)
    summary_body_bytes: int | None = Field(ge=0)
    completed_build_seal: bool = False


class DayRetentionPreview(IntervalContract):
    assessment_scope: Literal["daily_layer_age_and_storage_only"] = (
        "daily_layer_age_and_storage_only"
    )
    deletion_enabled: Literal[False] = False
    dependencies_assessed: Literal[False] = False
    node_id: str
    timezone: str
    read_at: AwareDatetime
    keep_completed_weeks: int
    retain_from: date
    days: tuple[DayRetentionPreviewItem, ...] = Field(max_length=7)


class DayRetentionPreviewService:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.storage = DailyReportStorageService(sessions)
        self.clock = clock or (lambda: datetime.now(UTC))

    def read_in_transaction(
        self, db: Session, actor: ActorContext, query: DayRetentionPreviewQuery
    ) -> DayRetentionPreview:
        query = DayRetentionPreviewQuery.model_validate(query.model_dump(mode="json"))
        saved = self.storage.read_in_transaction(
            db,
            actor,
            DailyStorageQuery(
                node_id=query.node_id,
                mode="node",
                days=tuple(
                    DailyStorageReference.model_validate(day.model_dump(exclude={"day"}))
                    for day in query.days
                ),
            ),
        )
        now = utc(self.clock())
        today = now.astimezone(ZoneInfo(query.timezone)).date()
        cutoff = today - timedelta(days=today.weekday() + 7 * query.keep_completed_weeks)
        ids = tuple(day.snapshot_id for day in query.days)
        intervals = UsageWindowRepository(db).stored_body_bytes(query.node_id, ids)
        summaries = DailyUsageRollupRepository(db).stored_body_bytes(query.node_id, ids)
        seals = BuildSealRepository(db).snapshot_references(query.node_id, ids)
        items = []
        for day in query.days:
            value = saved[day.snapshot_id]
            interval = intervals.get(day.snapshot_id)
            summary = summaries.get(day.snapshot_id)
            state = (
                "intervals_missing"
                if not value.intervals_available or interval is None
                else "summary_missing"
                if not value.daily_summary_available or summary is None
                else "within_retention"
                if day.day >= cutoff
                else "review_required"
            )
            items.append(
                DayRetentionPreviewItem(
                    day=day.day,
                    snapshot_id=day.snapshot_id,
                    state=state,
                    interval_body_bytes=interval,
                    summary_body_bytes=summary,
                    completed_build_seal=day.snapshot_id in seals,
                )
            )
        self.storage.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=actor.actor_id,
                permission="usage.read_all",
                scope=AccessScope(type="node", id=query.node_id),
            ),
        )
        return DayRetentionPreview(
            node_id=query.node_id,
            timezone=query.timezone,
            read_at=now,
            keep_completed_weeks=query.keep_completed_weeks,
            retain_from=cutoff,
            days=tuple(items),
        )
