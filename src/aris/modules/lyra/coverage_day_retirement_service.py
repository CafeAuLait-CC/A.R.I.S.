"""Finite original-day leaf retirement; Core deletion is an injected public boundary."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import natural_week_start_utc, utc
from aris.modules.lyra.coverage_day_retirement_models import CoverageDayRetirementRow
from aris.modules.lyra.coverage_day_retirement_reader import ClosedCoverageDayReader
from aris.modules.lyra.coverage_day_retirement_repo import (
    CoverageDayRetirementRepository,
    coverage_day_source_key,
    lock_coverage_day_source,
)
from aris.modules.lyra.coverage_day_retirement_schemas import CoverageDaySeal
from aris.modules.lyra.coverage_fragment import StoredCoverageFragment
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import (
    CoverageStreamPosition,
    StoredCoverageStreamStep,
    initial_stream_position,
)
from aris.modules.lyra.current_period_repo import CurrentPeriodCoverageRepository
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.source_prefix_boundary import capture_source_boundary_in_transaction
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan

ExpireCoverageLogs = Callable[
    [
        Session,
        CoverageDaySeal,
        tuple[StoredCoverageStreamStep, ...],
        dict[UUID, StoredCoverageFragment],
        Callable[[], None],
    ],
    None,
]


def next_coverage_week(now: datetime, zone: str) -> datetime:
    monday = datetime.fromisoformat(natural_week_start_utc(utc(now).isoformat(), zone, 0))
    return (monday.astimezone(ZoneInfo(zone)) + timedelta(days=7)).astimezone(UTC)


class CoverageDayMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[TraceRetentionPlan, ...],
        expire_logs: ExpireCoverageLogs,
        *,
        enabled: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.sessions, self.plans, self.enabled, self.expire_logs = (
            sessions,
            plans,
            enabled,
            expire_logs,
        )
        self.clock = clock or (lambda: datetime.now(UTC))
        self.reader = ClosedCoverageDayReader()
        self.after: str | None = None
        self.period: datetime | None = None
        self.finished = False
        self.discovery_more = False
        self.busy_until: datetime | None = None
        if enabled and not plans:
            raise ValueError("Coverage day retirement requires explicit original source plans")

    @staticmethod
    def _begin(db: Session) -> None:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        transaction_budget(db, 1000, 2000, 10000)

    def _before(self) -> datetime:
        return min(
            datetime.fromisoformat(
                natural_week_start_utc(
                    utc(self.clock()).isoformat(), p.timezone, p.keep_complete_weeks
                )
            )
            for p in self.plans
        )

    def dependencies_completed(self) -> None:
        """Revisit earlier skipped days after a committed upstream completion."""
        if self.enabled:
            self.after, self.finished, self.discovery_more = None, False, True

    def discover(self) -> int:
        if not self.enabled:
            return 0
        before = self._before()
        if self.period != before:
            self.period, self.after, self.finished = before, None, False
        if self.finished:
            self.discovery_more = False
            return 0
        count = 0
        scan_after = self.after
        with self.sessions() as db:
            self._begin(db)
            ids = self.reader.candidates(
                db, tuple(sorted({p.source.node_id for p in self.plans})), before, self.after
            )
            for id in ids:
                scan_after = str(id)
                # Recheck the preliminary proof behind the producer gate and original stream lock.
                seal = self.reader.original(db, id, self.plans, before, utc(self.clock()))
                if seal is None:
                    candidate = self.reader.source_candidate(
                        db, id, self.plans, before, utc(self.clock())
                    )
                    if candidate is None or candidate.state.position.source is None:
                        continue
                    lock_coverage_day_source(
                        db, candidate.state.plan.configuration.fingerprint, shared=False
                    )
                    CoverageStreamRepository(db).lock(candidate.state.plan.request.id)
                    # Authority can change while waiting for the original gates.
                    candidate = self.reader.source_candidate(
                        db, id, self.plans, before, utc(self.clock())
                    )
                    if candidate is None or candidate.state.position.source is None:
                        continue
                    boundary = capture_source_boundary_in_transaction(
                        db, candidate.plan.trace, candidate.state.position.source, utc(self.clock())
                    )
                    if boundary is None:
                        continue
                    seal = self.reader.original(db, id, self.plans, before, utc(self.clock()))
                    if seal is None:
                        raise DomainError(
                            "CONFLICT", "Captured coverage source boundary differs", 409
                        )
                repo = CoverageDayRetirementRepository(db)
                stream = seal.state.plan.request.id
                if repo.row(stream) is not None:
                    continue
                lock_coverage_day_source(
                    db, seal.state.plan.configuration.fingerprint, shared=False
                )
                CoverageStreamRepository(db).lock(stream)
                if repo.row(stream) is not None:
                    continue
                self.reader.verify(db, seal)
                fragments = CurrentPeriodCoverageRepository(db).fragments(seal.state)
                header = DayDetailRepository(db).provenance(id)
                if header is None or (
                    header.consolidated_source is not None
                    and len(fragments) != header.consolidated_source.fragments
                ):
                    raise DomainError("CONFLICT", "Original saved coverage chain differs", 409)
                db.add(
                    CoverageDayRetirementRow(
                        stream_id=str(stream),
                        snapshot_id=str(id),
                        work_id=str(seal.work_id),
                        prefix_id=str(seal.source_prefix.id),
                        fingerprint=seal.fingerprint,
                        canonical_seal=canonical_trace(seal),
                        canonical_cursor=canonical_trace(initial_stream_position(seal.state.plan)),
                        after_revision=0,
                        retired_fragments=0,
                        removed_bytes=0,
                        state="ready",
                        failures=0,
                        transient_guard=None,
                        canonical_batch=None,
                        available_at=utc(self.clock()),
                        reason=None,
                        created_at=seal.sealed_at,
                        updated_at=seal.sealed_at,
                    )
                )
                db.flush()
                count += 1
            commit_owned_transaction(db)
        self.after = scan_after
        self.finished = len(ids) < 2
        self.discovery_more = not self.finished
        return count

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            due = CoverageDayRetirementRepository(db).next_due_at(
                tuple(p.plan_id for p in self.plans)
            )
        return min(
            (
                *([max(utc(due), self.busy_until or utc(due))] if due is not None else []),
                *[next_coverage_week(utc(self.clock()), p.timezone) for p in self.plans],
            )
        )

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return CoverageDayRetirementRepository(db).failed_count(
                tuple(p.plan_id for p in self.plans)
            )

    def run_once(self) -> dict[str, object]:
        if not self.enabled:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        selected = None
        now = utc(self.clock())
        if self.busy_until is not None and now < self.busy_until:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        seal: CoverageDaySeal | None = None
        try:
            with self.sessions() as db:
                self._begin(db)
                repo = CoverageDayRetirementRepository(db)
                selected = repo.due_id(tuple(p.plan_id for p in self.plans), now)
                if selected is None:
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                seal = repo.seal(UUID(selected))
                if seal is None or seal.scope not in self.plans:
                    raise DomainError("CONFLICT", "Closed coverage scope differs", 409)
                lock_coverage_day_source(
                    db, seal.state.plan.configuration.fingerprint, shared=False
                )
                CoverageStreamRepository(db).lock(UUID(selected))
                row = repo.row(UUID(selected), lock=True)
                if (
                    row is None
                    or row.state not in {"ready", "blocked"}
                    or row.available_at is None
                    or utc(row.available_at) > now
                ):
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                self.reader.verify(db, seal)
                steps, fragments = CoverageStreamRepository(db).page(
                    UUID(selected), row.after_revision
                )
                if not steps:
                    raise DomainError("CONFLICT", "Retiring coverage chain is incomplete", 409)
                cursor = CoverageStreamPosition.model_validate_json(row.canonical_cursor)
                for step in steps:
                    if step.before != cursor:
                        raise DomainError("CONFLICT", "Original retiring step chain differs", 409)
                    cursor = step.position()
                if repo.shared_fragments(UUID(selected), tuple(fragments)):
                    raise DomainError(
                        "RETAINED_SOURCE_DEPENDENCY", "Another source still needs the fragment", 503
                    )
                if (
                    cursor.revision == seal.state.position.revision
                    and cursor != seal.state.position
                ):
                    raise DomainError("CONFLICT", "Retiring day end differs", 409)
                batch = [
                    {
                        "id": str(s.request.id),
                        "revision": s.before.revision + 1,
                        "fingerprint": s.fingerprint,
                        "event_id": str(s.event_id),
                        "fragment_id": str(s.fragment.id) if s.fragment else None,
                        "fragment_fingerprint": fragments[s.fragment.id].fingerprint
                        if s.fragment
                        else None,
                        "canonical_bytes": len(canonical_trace(s).encode())
                        + (
                            len(canonical_trace(fragments[s.fragment.id]).encode())
                            if s.fragment
                            else 0
                        ),
                    }
                    for s in steps
                ]
                row.state, row.transient_guard, row.canonical_batch = (
                    "running",
                    1,
                    json.dumps({"steps": batch}, sort_keys=True, separators=(",", ":")),
                )
                db.flush()
                removed = sum(
                    len(canonical_trace(v).encode()) for v in (*steps, *fragments.values())
                )
                self.expire_logs(
                    db,
                    seal,
                    steps,
                    fragments,
                    lambda: repo.delete_page(tuple(s.request.id for s in steps), tuple(fragments)),
                )
                row.after_revision = cursor.revision
                row.canonical_cursor = canonical_trace(cursor)
                row.retired_fragments += len(fragments)
                row.removed_bytes += removed
                row.state = (
                    "completed" if cursor.revision == seal.state.position.revision else "ready"
                )
                row.transient_guard, row.canonical_batch, row.reason = None, None, None
                row.updated_at = now
                row.available_at = now if row.state == "ready" else None
                db.flush()
                if row.state == "completed" and repo.remaining(UUID(selected)):
                    raise DomainError(
                        "CONFLICT", "Completed coverage day still has journal rows", 409
                    )
                commit_owned_transaction(db)
                return {
                    "state": row.state,
                    "retired": len(steps) + len(fragments),
                    "removed_bytes": removed,
                }
        except (DomainError, DBAPIError) as error:
            if selected is None:
                raise
            if (
                isinstance(error, DBAPIError)
                and seal is not None
                and getattr(error.orig, "sqlstate", None) == "55P03"
                and error.statement is not None
                and error.statement.startswith("SELECT pg_advisory_xact_lock(")
                and isinstance(error.params, dict)
                and error.params.get("key")
                == coverage_day_source_key(seal.state.plan.configuration.fingerprint)
            ):
                self.busy_until = now + timedelta(seconds=1)
                return {
                    "state": "blocked",
                    "reason": "WAITING_COVERAGE_DAY_OWNER",
                    "retired": 0,
                    "removed_bytes": 0,
                }
            code = error.code if isinstance(error, DomainError) else database_failure(error)
            with self.sessions() as db:
                self._begin(db)
                row = CoverageDayRetirementRepository(db).row(UUID(selected), lock=True)
                if row is None or row.state == "completed":
                    return {"state": "lost_work", "retired": 0, "removed_bytes": 0}
                blocked = code == "RETAINED_SOURCE_DEPENDENCY"
                if not blocked:
                    row.failures += 1
                row.state = "blocked" if blocked or row.failures < 3 else "failed"
                row.reason = code
                row.updated_at = now
                row.available_at = (
                    next_coverage_week(
                        now, CoverageDaySeal.model_validate_json(row.canonical_seal).scope.timezone
                    )
                    if blocked
                    else now + timedelta(seconds=60 * row.failures)
                    if row.failures < 3
                    else None
                )
                commit_owned_transaction(db)
                return {"state": row.state, "reason": code, "retired": 0, "removed_bytes": 0}
