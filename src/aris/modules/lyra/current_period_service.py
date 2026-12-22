"""Own captured week facts from saved days and one compact current-day journal."""

from collections.abc import Callable
from datetime import UTC, datetime
from math import isfinite
from time import monotonic
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import owned_transaction_budget, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck, CapturedLedgerWindow
from aris.modules.lyra.captured_ledger_service import check_captured_ledger
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.current_coverage_progress import (
    CurrentDayCoverageProgress,
    CurrentDayCoverageQuery,
)
from aris.modules.lyra.current_coverage_progress_service import (
    CurrentDayCoverageService,
    day_progress,
)
from aris.modules.lyra.current_period_repo import CurrentPeriodCoverageRepository
from aris.modules.lyra.current_period_schemas import (
    CurrentCoveragePart,
    CurrentPeriodCoverage,
    CurrentPeriodCoverageRequest,
)
from aris.modules.lyra.current_session_service import (
    CapturedSessionRequest,
    CurrentCapturedSessionService,
    captured_session_fingerprint,
)
from aris.modules.lyra.daily_aggregate_schemas import DailyAggregateSuccessor
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.daily_session_occupancy import DailySessionOccupancy
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.recorded_model_totals import RecordedModelTotals
from aris.modules.lyra.recorded_usage import MICROSECOND
from aris.modules.lyra.trace_consumer_schemas import trace_fingerprint
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.lyra.window_schemas import UsageWindowQuery, WindowCoverageCell
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


def _known_windows(
    cells: tuple[WindowCoverageCell, ...], head: UsageLedgerHead, start: datetime, end: datetime
) -> tuple[CapturedLedgerWindow, ...]:
    windows: list[CapturedLedgerWindow] = []
    for cell in cells:
        left, right = max(start, cell.start_at), min(end, cell.end_at)
        if (
            cell.state not in {"recorded", "observed_idle"} and not cell.credited_owner_ids
        ) or left >= right:
            continue
        if windows and windows[-1].gpu_uuid == cell.gpu_uuid and windows[-1].end_at == left:
            windows[-1] = windows[-1].model_copy(update={"end_at": right})
        else:
            windows.append(
                CapturedLedgerWindow(gpu_uuid=cell.gpu_uuid, start_at=left, end_at=right, head=head)
            )
    return tuple(windows)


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
    sessions: DailySessionOccupancy | None = None,
    owner_id: UUID | None = None,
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
            **(
                _session_fields(sessions, start, processed, owner_id, fingerprint, count)
                if sessions is not None
                else {}
            ),
        }
    )


def _session_fields(
    evidence: DailySessionOccupancy,
    start: datetime,
    end: datetime,
    owner_id: UUID | None,
    origin: str | None,
    count: int,
) -> dict[str, int | bool | str]:
    evidence = DailySessionOccupancy.model_validate(evidence.model_dump(mode="json"))
    if (evidence.start_at, evidence.end_at) != (start, end) or owner_id is None or origin is None:
        raise DomainError("CONFLICT", "Session evidence differs from its captured period", 409)
    return {
        "own_verified_retained_gap_microseconds": sum(
            gap.microseconds for gap in evidence.retained_gaps if gap.owner_id == owner_id
        ),
        "gap_assessment_complete": evidence.adjacent_context_loaded
        and evidence.unverified_gap_microseconds == 0,
        "unverified_short_gap_microseconds": evidence.unverified_gap_microseconds,
        # Without both adjacent windows, a later observation can still join a
        # session across either edge. Bound that possibility by two rule windows
        # per GPU, clipped to the captured time; never treat missing context as 0.
        "session_boundary_uncertainty_gpu_microseconds": (
            0
            if evidence.adjacent_context_loaded
            else min(
                count * ((end - start) // MICROSECOND),
                count * 2 * evidence.rule.maximum_interruption_seconds * 1000000,
            )
        ),
        "session_evidence_fingerprint": trace_fingerprint(
            "current_period_session", origin + ":" + captured_session_fingerprint(evidence)
        ),
    }


def _assemble(
    query: UsageWindowQuery,
    configuration_fingerprint: str,
    count: int,
    parts: tuple[CurrentCoveragePart, ...],
    read_at: datetime,
    ledger_check: CapturedLedgerCheck | None = None,
) -> CurrentPeriodCoverage:
    amounts = [
        part.own_verified_microseconds
        for part in parts
        if part.own_verified_microseconds is not None
    ]
    gaps = [
        part.own_verified_retained_gap_microseconds
        for part in parts
        if part.own_verified_retained_gap_microseconds is not None
    ]
    draft = CurrentPeriodCoverage.model_construct(
        query=query,
        configuration_fingerprint=configuration_fingerprint,
        gpu_count=count,
        parts=parts,
        ledger_check=ledger_check,
        own_verified_microseconds=sum(amounts) if amounts else None,
        own_verified_retained_gap_microseconds=sum(gaps) if gaps else None,
        own_verified_session_microseconds=sum(amounts) + sum(gaps) if amounts and gaps else None,
        verified_short_gaps_included=bool(gaps),
        session_evidence_state="not_assessed"
        if not gaps
        else "assessed"
        if all(part.gap_assessment_complete is True for part in parts)
        else "partial",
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
        read_at=read_at,
        fingerprint="0" * 64,
    )
    return CurrentPeriodCoverage.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


class CurrentPeriodCoverageService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        clock: Callable[[], datetime] | None = None,
        current_sessions: CurrentCapturedSessionService | None = None,
        totals_reader: IndexedUsageHistoryService | None = None,
    ) -> None:
        self.sessions, self.access = sessions, AccessService(sessions)
        self.clock = clock or (lambda: datetime.now(UTC))
        if totals_reader is not None and totals_reader.sessions is not sessions:
            raise ValueError("Combined quota reads require the same session factory")
        self.totals_reader = totals_reader
        self.current_sessions = current_sessions
        self.progress_reader = CurrentDayCoverageService(sessions, clock=self.clock)

    def _read(
        self,
        db: Session,
        actor: ActorContext,
        request: CurrentPeriodCoverageRequest,
        deadline: float,
        with_progress: bool,
    ) -> tuple[
        CurrentPeriodCoverage, CapturedSessionRequest | None, CurrentDayCoverageProgress | None
    ]:
        query, config = request.query, request.configuration
        count = len(config.gpu_uuids)
        parts = []
        ledger_windows: list[CapturedLedgerWindow] = []
        session_request = None
        periods = request.periods()
        snapshots = UsageWindowRepository(db)
        repository = CurrentPeriodCoverageRepository(db)
        repository.check_snapshot_budget(request.daily_snapshot_ids)
        days = DailyUsageRollupRepository(db).get(query.node_id, request.daily_snapshot_ids)
        details = snapshots.current_days(
            tuple(id for id, day in days.items() if not isinstance(day, DailyAggregateSuccessor))
        )
        for (start, end), id in zip(periods, request.daily_snapshot_ids, strict=False):
            saved = days.get(id)
            if isinstance(saved, DailyAggregateSuccessor):
                raise DomainError(
                    "CONFLICT", "Archived daily aggregates cannot be current-period detail", 409
                )
            snapshot = details.get(id)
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
            ledger_windows.extend(
                _known_windows(snapshot.window.cells, snapshot.window.ledger, start, end)
            )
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
                        if actor.actor_id in row.credited_owner_ids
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
                    sessions=saved.daily_session,
                    owner_id=actor.actor_id,
                )
            )
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Current period read budget exceeded", 503
                )
        progress = None
        include_today = len(periods) > len(request.daily_snapshot_ids)
        state = None
        if include_today or with_progress:
            # At exactly local midnight the progress belongs to the new day.
            # It does not contribute a duration to the period that just ended.
            day = coverage_day_query(
                query.node_id,
                query.end_at.astimezone(ZoneInfo(query.timezone)).date(),
                query.timezone,
            )
            state = CoverageStreamRepository(db).get(coverage_day_id(config.fingerprint, day))
            if state is not None and (
                state.plan.configuration != config or state.plan.request.query != day
            ):
                raise DomainError("CONFLICT", "Current day differs from its configured period", 409)
            if with_progress:
                progress = day_progress(
                    db,
                    CurrentDayCoverageQuery(
                        node_id=query.node_id,
                        timezone=query.timezone,
                        at=query.end_at,
                        expected_configuration_fingerprint=config.fingerprint,
                    ),
                    day,
                    state,
                    self.clock(),
                )
        if include_today:
            start, end = periods[-1]
            if state is None or state.position.covered_until <= start:
                parts.append(_part(start, end, "current_day", count))
            else:
                fragments = repository.fragments(state)
                if not fragments:
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE", "Captured day has no matching fragments", 503
                    )
                processed = min(end, state.position.covered_until)
                own = known = unknown = uncovered = 0
                for capture in fragments:
                    fragment = capture.fragment
                    ledger_windows.extend(
                        _known_windows(fragment.cells, fragment.ledger, start, processed)
                    )
                    for cell in capture.fragment.cells:
                        amount = max(
                            0,
                            (min(processed, cell.end_at) - max(start, cell.start_at))
                            // MICROSECOND,
                        )
                        if actor.actor_id in cell.credited_owner_ids:
                            own += amount
                        if cell.state in ("recorded", "observed_idle"):
                            known += amount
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
                latest = fragments[-1].fragment
                if not state.position.requires_rebuild:
                    session_request = CapturedSessionRequest(
                        query=UsageWindowQuery(
                            node_id=query.node_id,
                            start_at=start,
                            end_at=processed,
                            timezone=query.timezone,
                        ),
                        ledger=latest.ledger,
                        captured_at=latest.read_at,
                        identity_revision=latest.identity_revision,
                        origin_fingerprint=state.position.fingerprint,
                    )
        return (
            _assemble(
                query.model_copy(update={"owner_id": actor.actor_id}),
                config.fingerprint,
                count,
                tuple(parts),
                self.clock(),
                check_captured_ledger(
                    db, query, config, request.ledger_anchor, tuple(ledger_windows)
                )
                if request.ledger_anchor is not None
                else None,
            ),
            session_request,
            progress,
        )

    def read(
        self,
        actor: ActorContext,
        request: CurrentPeriodCoverageRequest,
        *,
        deadline: float | None = None,
    ) -> CurrentPeriodCoverage:
        return self._authorized_read(actor, request, deadline, with_progress=False)[0]

    def read_with_progress(
        self, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> tuple[CurrentPeriodCoverage, CurrentDayCoverageProgress]:
        coverage, progress, _ = self._authorized_read(actor, request, None, with_progress=True)
        if progress is None:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Day progress is unavailable", 503)
        return coverage, progress

    def read_with_totals(
        self, actor: ActorContext, request: CurrentPeriodCoverageRequest
    ) -> tuple[RecordedModelTotals, CurrentPeriodCoverage, CurrentDayCoverageProgress]:
        """Derive the anchor from this snapshot, never replace a supplied one."""
        if self.totals_reader is None or request.ledger_anchor is not None:
            raise DomainError("CONFLICT", "Expected an unanchored current quota request", 409)
        coverage, progress, totals = self._authorized_read(
            actor, request, None, with_progress=True, with_totals=True
        )
        if totals is None or progress is None:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current quota evidence is unavailable", 503
            )
        return totals, coverage, progress

    def _authorized_read(
        self,
        actor: ActorContext,
        request: CurrentPeriodCoverageRequest,
        deadline: float | None,
        *,
        with_progress: bool,
        with_totals: bool = False,
    ) -> tuple[
        CurrentPeriodCoverage, CurrentDayCoverageProgress | None, RecordedModelTotals | None
    ]:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        request = CurrentPeriodCoverageRequest.model_validate(request.model_dump(mode="json"))
        access = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_own",
            scope=AccessScope(type="node", id=request.query.node_id),
        )
        if deadline is not None and (not isfinite(deadline) or monotonic() >= deadline):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Current period read budget elapsed", 503)
        now, deadline = (
            self.clock(),
            min(deadline, monotonic() + 10) if deadline is not None else monotonic() + 10,
        )
        if now.tzinfo is None or now.utcoffset() is None or request.query.end_at > now:
            raise DomainError("VALIDATION_ERROR", "Current period end is not reached", 422)
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                totals = None
                if with_totals and self.totals_reader is not None:
                    # Keep the ledger reader's own deadline without letting it
                    # shorten the enclosing transaction for coverage queries.
                    if not db.in_transaction():
                        db.begin()
                    with owned_transaction_budget(db, 100, 1000, 10000):
                        history = UsageHistoryQuery(
                            node_id=request.query.node_id,
                            start_at=request.query.start_at,
                            end_at=request.query.end_at,
                            timezone=request.query.timezone,
                        )
                        totals = self.totals_reader.model_totals_in_transaction(db, actor, history)
                        request = request.model_copy(update={"ledger_anchor": totals.ledger})
                        result, session_request, progress = self._read(
                            db, actor, request, deadline, with_progress
                        )
                else:
                    transaction_budget(db, 100, 1000, 10000)
                    self.access.require_in_transaction(db, access)
                    result, session_request, progress = self._read(
                        db, actor, request, deadline, with_progress
                    )
            if session_request is not None and self.current_sessions is not None:
                try:
                    evidence = self.current_sessions.read(
                        actor, session_request, deadline=min(deadline - 0.25, monotonic() + 6)
                    )
                except DomainError as error:
                    if error.code not in {
                        "RETRYABLE_DATABASE_ERROR",
                        "DEPENDENCY_UNAVAILABLE",
                        "USAGE_REPORT_TOO_LARGE",
                    }:
                        raise
                else:
                    if any(gap.owner_id != actor.actor_id for gap in evidence.retained_gaps):
                        raise DomainError(
                            "CONFLICT", "Captured own sessions contain another owner", 409
                        )
                    part = result.parts[-1]
                    updated = CurrentCoveragePart.model_validate(
                        {
                            **part.model_dump(mode="json"),
                            **_session_fields(
                                evidence,
                                part.start_at,
                                part.processed_until,
                                actor.actor_id,
                                part.source_fingerprint,
                                result.gpu_count,
                            ),
                        }
                    )
                    result = _assemble(
                        result.query,
                        result.configuration_fingerprint,
                        result.gpu_count,
                        (*result.parts[:-1], updated),
                        self.clock(),
                        result.ledger_check,
                    )
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.access.require_in_transaction(db, access)
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Current period read budget exceeded", 503
                )
            return result, progress, totals
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current period database is unavailable", 503
            ) from None
