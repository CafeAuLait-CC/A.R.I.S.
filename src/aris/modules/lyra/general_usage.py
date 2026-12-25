"""Anonymous recorded totals for general statistics, never individual usage details."""

from datetime import date
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract, AccessRequest, AccessScope
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.time import calendar_boundaries
from aris.modules.lyra.daily_aggregate_schemas import source_summary_fingerprint
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.indexed_usage_history import indexed_usage_summary
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.usage_history import UsageHistoryDay, UsageHistoryQuery, recorded_usage_days


class GeneralUsageTotal(AccessContract):
    node_id: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    recorded_microseconds: int = Field(ge=0)
    gpu_count: int = Field(ge=0)
    days: tuple[UsageHistoryDay, ...] = Field(default=(), max_length=368)
    source_coverage: Literal["unknown"] = "unknown"
    total_usage_microseconds: None = None
    quota_usage_available: Literal[False] = False


class GeneralUsageService(IndexedUsageHistoryService):
    def saved_activity_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        node_id: str,
        timezone: str,
        refs: dict[date, tuple[UUID, str | None, str | None]],
    ) -> dict[date, tuple[int, bool]]:
        """Only recorded physical time, never users, devices, intervals or raw samples."""
        authority = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_general",
            scope=AccessScope(type="node", id=node_id),
        )
        self.access.require_in_transaction(db, authority)
        if len(refs) > 365 or len({ref[0] for ref in refs.values()}) != len(refs):
            raise DomainError("CONFLICT", "Invalid daily activity sources", 409)
        result = {}
        repo = DailyUsageRollupRepository(db)
        dates = list(refs)
        for offset in range(0, len(dates), 64):
            batch = dates[offset : offset + 64]
            saved = repo.get(node_id, tuple(refs[d][0] for d in batch))
            for day in batch:
                key, snapshot, rollup = refs[day]
                value = saved.get(key)
                if value is None:
                    continue
                bounds = calendar_boundaries(day, day, timezone)
                if (
                    value.grain != "day"
                    or value.detail_scope != "node"
                    or len(value.buckets) != 1
                    or value.query.owner_id is not None
                    or value.query.node_id != node_id
                    or value.query.timezone != timezone
                    or (value.query.start_at, value.query.end_at) != bounds
                    or (value.buckets[0].start_at, value.buckets[0].end_at) != bounds
                    or value.query.end_at > self._now()
                    or (
                        snapshot is not None
                        and (snapshot, rollup)
                        != (value.snapshot_fingerprint, source_summary_fingerprint(value))
                    )
                ):
                    raise DomainError("CONFLICT", "Daily activity source differs", 409)
                recorded = sum(
                    r.microseconds for r in value.buckets[0].durations if r.state == "recorded"
                )
                if recorded != value.verified_usage_microseconds:
                    raise DomainError("CONFLICT", "Daily activity total differs", 409)
                result[day] = (recorded, value.coverage != "complete")
        return result

    def total(
        self, actor: ActorContext, query: UsageHistoryQuery, *, include_days: bool = False
    ) -> GeneralUsageTotal:
        query = UsageHistoryQuery.model_validate(query.model_dump(mode="json"))
        authority = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_general",
            scope=AccessScope(type="node", id=query.node_id),
        )
        with self.sessions() as session, session.no_autoflush:
            transaction_budget(session, 100, 1000, self.timeout_ms)
            self.access.require_in_transaction(session, authority)
            if query.end_at > self._now():
                raise DomainError("VALIDATION_ERROR", "Usage window has not ended", 422)
            window = self._window_in_transaction(
                session,
                query,
                owner_id=None,
                deadline=monotonic() + self.timeout_ms / 1000,
            )
            history = indexed_usage_summary(query, window)
            result = GeneralUsageTotal(
                node_id=history.node_id,
                start_at=history.start_at,
                end_at=history.end_at,
                recorded_microseconds=history.recorded_microseconds,
                gpu_count=history.gpu_count,
                days=recorded_usage_days(
                    query, ((entry.start_at, entry.end_at) for entry in window.active)
                )
                if include_days
                else (),
            )
            self.access.require_in_transaction(session, authority)
            return result
