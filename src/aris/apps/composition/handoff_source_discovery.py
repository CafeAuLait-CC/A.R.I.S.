"""Finite handoff closure discovery shares the existing retention runner's deadlines."""

from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_schemas import BuildProofMaintenanceContext
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.handoff_proof_maintenance import HandoffProofMaintenance
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.method_closure_schemas import AccountingHandoffClosure
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition


class HandoffSourceDiscovery:
    def __init__(
        self,
        builds: CompletedBuildMaintenance,
        plans: tuple[CoverageScheduleDefinition, ...],
        on_closed: Callable[[Session, AccountingHandoffClosure], None],
        *,
        retry_seconds: int,
    ) -> None:
        self.builds, self.on_closed, self.retry_seconds = builds, on_closed, retry_seconds
        self.pending: dict[str, tuple[CoverageScheduleDefinition, datetime, datetime]] = {}
        self.failures: dict[str, int] = {}
        self.attention: dict[str, str] = {}
        self.candidates: dict[str, list[CoverageScheduleDefinition]] = {}
        self.bound: set[str] = set()
        for plan in plans:
            h = plan.configuration.handoff
            if h is None:
                continue
            zone = ZoneInfo(plan.calendar.timezone)
            day = h.cutover.compute_observed_at.astimezone(zone).date()
            end = datetime.combine(
                day + timedelta(days=7 - day.weekday()), time.min, zone
            ).astimezone(UTC)
            key = plan.configuration.fingerprint
            self.candidates.setdefault(key, []).append(plan)
            if key not in self.pending or end < self.pending[key][2]:
                self.pending[key] = plan, end, end

    def next_due_at(self) -> datetime | None:
        return min((due for _, _, due in self.pending.values()), default=None)

    def step(self) -> bool:
        """One real action per drain; no SQL before due or after a durable closure."""
        now = self.builds.clock()
        for key, (plan, before, due) in tuple(self.pending.items()):
            if due > now:
                continue
            try:
                if key not in self.bound:
                    # Several report calendars can use one processing source.
                    # Its genuine preserved prefix chooses the closure calendar.
                    with self.builds.sessions() as db:
                        transaction_budget(db, 100, 1000, 3000)
                        closed = AccountingClosureRepository(db).for_successor(key)
                        if closed is not None:
                            if closed.successor != plan.configuration:
                                raise DomainError(
                                    "CONFLICT", "Discovered accounting closure differs", 409
                                )
                            self.pending.pop(key)
                            continue
                        h = plan.configuration.handoff
                        assert h is not None
                        saved = UsageWindowRepository(db).get(h.snapshot_id)
                        if saved is None or saved.fingerprint != h.snapshot_fingerprint:
                            raise DomainError(
                                "CONFLICT", "Discovered accounting prefix differs", 409
                            )
                        selected = next(
                            (
                                p
                                for p in self.candidates[key]
                                if p.calendar.timezone == saved.window.query.timezone
                            ),
                            None,
                        )
                        if selected is None:
                            raise DomainError(
                                "CONFLICT", "Accounting source calendar is not configured", 409
                            )
                    plan = selected
                    zone = ZoneInfo(plan.calendar.timezone)
                    day = h.cutover.compute_observed_at.astimezone(zone).date()
                    before = datetime.combine(
                        day + timedelta(days=7 - day.weekday()), time.min, zone
                    ).astimezone(UTC)
                    self.pending[key] = plan, before, before
                    self.bound.add(key)
                    if before > now:
                        continue
                progress = HandoffProofMaintenance(self.builds, on_closed=self.on_closed).step(
                    BuildProofMaintenanceContext(request_id="handoff-source-discovery-" + key[:32]),
                    plan.configuration,
                    before=before,
                    timezone=plan.calendar.timezone,
                )
                if progress is not None:
                    self.failures.pop(key, None)
                    self.pending[key] = plan, before, now
                    return True
                with self.builds.sessions() as db:
                    transaction_budget(db, 100, 1000, 3000)
                    closed = AccountingClosureRepository(db).for_successor(key)
                if closed is not None:
                    if closed.successor != plan.configuration:
                        raise DomainError("CONFLICT", "Discovered accounting closure differs", 409)
                    self.pending.pop(key)
                else:
                    # A due, unfinished task can wait for its successor checkpoint.
                    # This deadline is absent once closure succeeds.
                    self.pending[key] = plan, before, now + timedelta(seconds=self.retry_seconds)
            except (DomainError, DBAPIError) as error:
                code = error.code if isinstance(error, DomainError) else database_failure(error)
                count = self.failures.get(key, 0) + 1
                self.failures[key] = count
                if code in {"RETRYABLE_DATABASE_ERROR", "DEPENDENCY_UNAVAILABLE"} and count < 3:
                    self.pending[key] = plan, before, now + timedelta(seconds=self.retry_seconds)
                else:
                    self.attention[key] = code
                    self.pending.pop(key)
        return False
