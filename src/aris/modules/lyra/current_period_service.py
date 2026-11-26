"""Own captured week facts from saved days and one compact current-day journal."""

from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.current_period_repo import CurrentPeriodCoverageRepository
from aris.modules.lyra.current_period_schemas import (
    CurrentCoveragePart,
    CurrentPeriodCoverage,
    CurrentPeriodCoverageRequest,
)
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.recorded_usage import MICROSECOND
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


def _part(
    start: datetime,
    end: datetime,
    source: str,
    count: int,
    *,
    fingerprint: str | None = None,
    processed: datetime | None = None,
    own: int | None = None,
    known: int = 0,
    unknown: int = 0,
    uncovered: int = 0,
    review: bool = False,
) -> CurrentCoveragePart:
    processed = processed or start
    return CurrentCoveragePart.model_validate(
        {
            "start_at": start,
            "end_at": end,
            "source": source,
            "source_fingerprint": fingerprint,
            "processed_until": processed,
            "own_verified_microseconds": own,
            "known_gpu_microseconds": known,
            "unknown_gpu_microseconds": unknown,
            "uncovered_gpu_microseconds": uncovered,
            "pending_gpu_microseconds": count * ((end - processed) // MICROSECOND),
            "requires_review": review,
        }
    )


class CurrentPeriodCoverageService:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions, self.access = sessions, AccessService(sessions)
        self.clock = clock or (lambda: datetime.now(UTC))

    def _read(
        self,
        db: Session,
        actor: ActorContext,
        request: CurrentPeriodCoverageRequest,
        deadline: float,
    ) -> CurrentPeriodCoverage:
        query, config = request.query, request.configuration
        count = len(config.gpu_uuids)
        parts = []
        periods = request.periods()
        snapshots = UsageWindowRepository(db)
        repository = CurrentPeriodCoverageRepository(db)
        repository.check_snapshot_budget(request.daily_snapshot_ids)
        days = DailyUsageRollupRepository(db).get(query.node_id, request.daily_snapshot_ids)
        for (start, end), id in zip(periods, request.daily_snapshot_ids, strict=False):
            saved = days.get(id)
            snapshot = snapshots.get(id) if saved is not None else None
            if saved is None:
                parts.append(_part(start, end, "saved_day", count))
                continue
            if snapshot is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Saved day source binding is unavailable", 503
                )
            expected = UsageWindowQuery(
                node_id=query.node_id, start_at=start, end_at=end, timezone=query.timezone
            )
            if (
                snapshot.window.configuration != config
                or snapshot.window.query != expected
                or saved.query != expected
                or saved.snapshot_fingerprint != snapshot.fingerprint
                or saved.grain != "day"
                or saved.detail_scope != "node"
                or saved.bucket_coverage != "node_cells"
                or len(saved.buckets) != 1
                or (saved.buckets[0].start_at, saved.buckets[0].end_at) != (start, end)
            ):
                raise DomainError(
                    "CONFLICT", "Saved day differs from the configured current period", 409
                )
            durations = saved.buckets[0].durations
            if any(row.gpu_uuid not in config.gpu_uuids for row in durations) or any(
                sum(row.microseconds for row in durations if row.gpu_uuid == gpu)
                != (end - start) // MICROSECOND
                for gpu in config.gpu_uuids
            ):
                raise DomainError("CONFLICT", "Saved day GPU time partition differs", 409)
            parts.append(
                _part(
                    start,
                    end,
                    "saved_day",
                    count,
                    fingerprint=saved.fingerprint,
                    processed=end,
                    own=sum(
                        row.microseconds
                        for row in durations
                        if row.state == "recorded" and row.owner_id == actor.actor_id
                    ),
                    known=sum(
                        row.microseconds
                        for row in durations
                        if row.state in ("recorded", "observed_idle")
                    ),
                    unknown=sum(row.microseconds for row in durations if row.state == "unknown"),
                    uncovered=sum(
                        row.microseconds for row in durations if row.state == "uncovered"
                    ),
                    review=not saved.source_prefix_complete,
                )
            )
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Current period read budget exceeded", 503
                )
        if len(periods) > len(request.daily_snapshot_ids):
            start, end = periods[-1]
            day = coverage_day_query(
                query.node_id, start.astimezone(ZoneInfo(query.timezone)).date(), query.timezone
            )
            state = CoverageStreamRepository(db).get(coverage_day_id(config.fingerprint, day))
            if state is not None and (
                state.plan.configuration != config or state.plan.request.query != day
            ):
                raise DomainError("CONFLICT", "Current day differs from its configured period", 409)
            if state is None or state.position.covered_until <= start:
                parts.append(_part(start, end, "current_day", count))
            else:
                fragments = repository.fragments(state)
                processed = min(end, state.position.covered_until)
                own = known = unknown = uncovered = 0
                for capture in fragments:
                    for cell in capture.fragment.cells:
                        amount = max(
                            0,
                            (min(processed, cell.end_at) - max(start, cell.start_at))
                            // MICROSECOND,
                        )
                        if cell.state in ("recorded", "observed_idle"):
                            known += amount
                            if cell.owner_id == actor.actor_id:
                                own += amount
                        elif cell.state == "unknown":
                            unknown += amount
                        else:
                            uncovered += amount
                parts.append(
                    _part(
                        start,
                        end,
                        "current_day",
                        count,
                        fingerprint=state.position.fingerprint,
                        processed=processed,
                        own=own,
                        known=known,
                        unknown=unknown,
                        uncovered=uncovered,
                        review=state.position.requires_rebuild,
                    )
                )
        amounts = [
            part.own_verified_microseconds
            for part in parts
            if part.own_verified_microseconds is not None
        ]
        draft = CurrentPeriodCoverage.model_construct(
            query=query.model_copy(update={"owner_id": actor.actor_id}),
            configuration_fingerprint=config.fingerprint,
            gpu_count=count,
            parts=tuple(parts),
            own_verified_microseconds=sum(amounts) if amounts else None,
            **{
                name: sum(getattr(part, name) for part in parts)
                for name in (
                    "known_gpu_microseconds",
                    "unknown_gpu_microseconds",
                    "uncovered_gpu_microseconds",
                    "pending_gpu_microseconds",
                )
            },
            requires_review=any(part.requires_review for part in parts),
            read_at=self.clock(),
            fingerprint="0" * 64,
        )
        return CurrentPeriodCoverage.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
        )

    def read(
        self, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> CurrentPeriodCoverage:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        request = CurrentPeriodCoverageRequest.model_validate(request.model_dump(mode="json"))
        access = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_own",
            scope=AccessScope(type="node", id=request.query.node_id),
        )
        now, deadline = self.clock(), monotonic() + 10
        if now.tzinfo is None or now.utcoffset() is None or request.query.end_at > now:
            raise DomainError("VALIDATION_ERROR", "Current period end is not reached", 422)
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                transaction_budget(db, 100, 1000, 10000)
                self.access.require_in_transaction(db, access)
                result = self._read(db, actor, request, deadline)
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.access.require_in_transaction(db, access)
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Current period read budget exceeded", 503
                )
            return result
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current period database is unavailable", 503
            ) from None
