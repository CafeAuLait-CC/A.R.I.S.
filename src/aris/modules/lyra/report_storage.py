"""Bounded, authorized storage metadata; it never rebuilds report contents."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


class DailyStorageReference(IntervalContract):
    snapshot_id: UUID
    expected_snapshot_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    expected_rollup_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def complete_reference(self) -> "DailyStorageReference":
        if (self.expected_snapshot_fingerprint is None) != (
            self.expected_rollup_fingerprint is None
        ):
            raise ValueError("A saved week requires both daily reference fingerprints")
        return self


class DailyStorageQuery(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["mine", "node"]
    days: tuple[DailyStorageReference, ...] = Field(min_length=1, max_length=7)

    @model_validator(mode="after")
    def unique_days(self) -> "DailyStorageQuery":
        if len({day.snapshot_id for day in self.days}) != len(self.days):
            raise ValueError("Daily storage references must be distinct")
        return self


class DailyReportStorage(IntervalContract):
    snapshot_id: UUID
    assessment_scope: Literal["saved_report_storage_metadata"] = "saved_report_storage_metadata"
    daily_summary_available: bool
    intervals_available: bool


class DailyReportStorageService:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self.access = AccessService(sessions)

    def read_in_transaction(
        self, db: Session, actor: ActorContext, query: DailyStorageQuery
    ) -> dict[UUID, DailyReportStorage]:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        query = DailyStorageQuery.model_validate(query.model_dump(mode="json"))
        request = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_own" if query.mode == "mine" else "usage.read_all",
            scope=AccessScope(type="node", id=query.node_id),
        )
        self.access.require_in_transaction(db, request)
        ids = tuple(day.snapshot_id for day in query.days)
        summaries = DailyUsageRollupRepository(db).reference_metadata(query.node_id, ids)
        intervals = UsageWindowRepository(db).interval_fingerprints(query.node_id, ids)
        result = {}
        for day in query.days:
            summary = summaries.get(day.snapshot_id)
            interval = intervals.get(day.snapshot_id)
            if day.expected_snapshot_fingerprint is not None and (
                (
                    summary is not None
                    and summary
                    != (day.expected_snapshot_fingerprint, day.expected_rollup_fingerprint)
                )
                or (interval is not None and interval != day.expected_snapshot_fingerprint)
            ):
                raise DomainError(
                    "CONFLICT", "Daily storage differs from its saved week reference", 409
                )
            if summary is not None and interval is not None and summary[0] != interval:
                raise DomainError("CONFLICT", "Daily summary and interval references differ", 409)
            result[day.snapshot_id] = DailyReportStorage(
                snapshot_id=day.snapshot_id,
                daily_summary_available=summary is not None,
                intervals_available=interval is not None,
            )
        self.access.require_in_transaction(db, request)
        return result
