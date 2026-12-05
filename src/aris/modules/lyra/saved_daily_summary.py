"""Own or node totals from one retained day; no interval, ledger or raw-sample reads."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_rollup import CoverageDuration
from aris.modules.lyra.daily_aggregate_schemas import DailyRollup, source_summary_fingerprint
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_schemas import UsageWindowQuery


class SavedDailySummary(IntervalContract):
    assessment_scope: Literal["saved_daily_summary"] = "saved_daily_summary"
    quota_usage_available: Literal[False] = False
    snapshot_id: UUID
    source_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    scope: Literal["mine", "node"]
    query: UsageWindowQuery
    coverage: Literal["complete", "partial", "unknown"]
    verified_usage_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    verified_retained_gap_microseconds: int | None = Field(ge=0)
    verified_session_microseconds: int | None = Field(ge=0)
    session_evidence_state: Literal["not_assessed", "partial", "assessed"]
    durations: tuple[CoverageDuration, ...]
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "saved_daily_summary_view", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def own_totals(self) -> "SavedDailySummary":
        if (
            (self.scope == "mine") != (self.query.owner_id is not None)
            or any(
                row.state != "recorded"
                or (self.scope == "mine" and row.owner_id != self.query.owner_id)
                for row in self.durations
            )
            or sum(row.microseconds for row in self.durations) != self.verified_usage_microseconds
            or (
                self.total_usage_microseconds is not None
                and self.total_usage_microseconds != self.verified_usage_microseconds
            )
            or (self.session_evidence_state == "not_assessed")
            != (self.verified_retained_gap_microseconds is None)
            or (self.verified_retained_gap_microseconds is None)
            != (self.verified_session_microseconds is None)
            or (
                self.verified_session_microseconds is not None
                and self.verified_session_microseconds
                != self.verified_usage_microseconds + (self.verified_retained_gap_microseconds or 0)
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Daily summary differs from its current member scope or saved totals")
        return self


class SavedDailySummaryReader:
    def __init__(self, windows: UsageWindowReader) -> None:
        self.windows = windows

    def read_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        id: UUID,
        *,
        node_id: str,
        mode: Literal["mine", "node"],
    ) -> SavedDailySummary:
        values = self.read_many_in_transaction(db, actor, (id,), node_id=node_id, mode=mode)
        if id not in values:
            raise DomainError("NOT_FOUND", "Saved daily summary is unavailable", 404)
        return values[id]

    def read_many_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        ids: tuple[UUID, ...],
        *,
        node_id: str,
        mode: Literal["mine", "node"],
    ) -> dict[UUID, SavedDailySummary]:
        if mode not in ("mine", "node") or not 1 <= len(ids) <= 7 or len(set(ids)) != len(ids):
            raise DomainError(
                "VALIDATION_ERROR", "Select at most seven distinct daily summaries", 422
            )
        owner = actor.actor_id if mode == "mine" else None
        if mode == "mine" and not self.windows.personal_node_projection:
            raise DomainError("PERMISSION_DENIED", "Personal daily summaries are unavailable", 403)
        self.windows.require_in_transaction(db, actor, node_id, owner, mode)
        saved = DailyUsageRollupRepository(db).get(node_id, ids)
        result = {id: self._view(value, owner, mode) for id, value in saved.items()}
        self.windows.require_in_transaction(db, actor, node_id, owner, mode)
        return result

    def _view(
        self, value: DailyRollup, owner: UUID | None, mode: Literal["mine", "node"]
    ) -> SavedDailySummary:
        id = value.snapshot_id
        if (
            value.grain != "day"
            or value.detail_scope != "node"
            or value.query.owner_id is not None
            or len(value.buckets) != 1
        ):
            raise DomainError("CONFLICT", "Daily summary is not a complete node calendar day", 409)
        bucket = value.buckets[0]
        bounds = calendar_boundaries(
            bucket.local_period_start, bucket.local_period_start, value.query.timezone
        )
        if (
            (value.query.start_at, value.query.end_at) != (bounds[0], bounds[-1])
            or (bucket.start_at, bucket.end_at) != (bounds[0], bounds[-1])
            or value.query.end_at > self.windows.clock()
        ):
            raise DomainError("CONFLICT", "Saved daily summary calendar differs", 409)
        node_verified = sum(row.microseconds for row in bucket.durations if row.state == "recorded")
        if node_verified != value.verified_usage_microseconds or (
            value.total_usage_microseconds is not None
            and value.total_usage_microseconds != node_verified
        ):
            raise DomainError("CONFLICT", "Saved daily summary totals differ", 409)
        rows = tuple(
            row
            for row in bucket.durations
            if row.state == "recorded" and (owner is None or row.owner_id == owner)
        )
        verified = sum(row.microseconds for row in rows)
        session = value.daily_session
        gaps = (
            sum(
                gap.microseconds
                for gap in session.retained_totals
                if owner is None or gap.owner_id == owner
            )
            if session
            else None
        )
        draft = SavedDailySummary.model_construct(
            snapshot_id=id,
            source_summary_fingerprint=source_summary_fingerprint(value),
            snapshot_fingerprint=value.snapshot_fingerprint,
            scope=mode,
            query=value.query.model_copy(update={"owner_id": owner}),
            coverage=value.coverage,
            verified_usage_microseconds=verified,
            total_usage_microseconds=verified
            if value.total_usage_microseconds is not None
            else None,
            verified_retained_gap_microseconds=gaps,
            verified_session_microseconds=verified + gaps if gaps is not None else None,
            session_evidence_state="not_assessed"
            if session is None
            else "partial"
            if session.unverified_gap_microseconds or not session.adjacent_context_loaded
            else "assessed",
            durations=rows,
            fingerprint="0" * 64,
        )
        result = SavedDailySummary.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
        )
        return result
