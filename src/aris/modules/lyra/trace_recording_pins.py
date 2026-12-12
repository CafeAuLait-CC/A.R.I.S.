"""Release only positively proved terminal stable-layout dependencies."""

from collections.abc import Callable
from itertools import batched
from time import monotonic
from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.lyra.stable_dispatch_repo import StableDispatchRepository
from aris.modules.lyra.stable_dispatch_schemas import StableDispatchState
from aris.modules.lyra.stable_window_plan_repo import StableWindowPlanRepository
from aris.modules.lyra.stable_window_plan_schemas import StoredStableWindowPlan
from aris.modules.lyra.terminal_layouts import (
    terminal_insufficient_layout,
    terminal_insufficient_parent,
)
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository

MAX_STABLE_PLANS = 512
MAX_PLAN_BYTES = 8 * 1024 * 1024


def recording_needs_trace_in_transaction(
    db: Session, ids: tuple[UUID, ...], *, deadline: float
) -> bool:
    return _recording_needs_trace(db, ids, deadline, terminal_insufficient_layout)


def recording_needs_retired_trace_in_transaction(
    db: Session, ids: tuple[UUID, ...], *, deadline: float
) -> bool:
    return _recording_needs_trace(db, ids, deadline, terminal_insufficient_parent)


def _recording_needs_trace(
    db: Session,
    ids: tuple[UUID, ...],
    deadline: float,
    terminal: Callable[
        [StoredStableWindowPlan, StableDispatchState | None, DomainEvent | None], bool
    ],
) -> bool:
    """Keep real work pinned, without rewriting plans, attempts or their history."""

    def check_deadline() -> None:
        if monotonic() >= deadline:
            raise DomainError(
                "RETRYABLE_DATABASE_ERROR", "Trace dependency inventory timed out", 503
            )

    check_deadline()
    repo = TraceRetirementWorkRepository(db)
    keys = repo.pending_stable_keys(ids)
    if len(keys) > MAX_STABLE_PLANS:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Trace stable dependencies exceed their budget", 503
        )
    consumed = 0
    dispatch = StableDispatchRepository(db)
    for batch in batched(keys, 64):
        check_deadline()
        plans = StableWindowPlanRepository(db).get_many(batch, max_bytes=MAX_PLAN_BYTES - consumed)
        attempts = dispatch.get_many(batch)
        events = dispatch.events(tuple(attempts.values()))
        for key in batch:
            check_deadline()
            plan = plans.get(key)
            if plan is None:
                raise DomainError("CONFLICT", "Pending trace stable plan disappeared", 409)
            consumed += len(canonical_trace(plan).encode())
            attempt = attempts.get(key)
            if not terminal(plan, attempt, events.get(str(attempt.event_id)) if attempt else None):
                return True
    # Read jobs after plans: dispatch may have atomically moved a plan to a job
    # between our reads. An empty/terminal plan inventory alone releases nothing.
    check_deadline()
    pending = repo.other_recording_pins(ids)
    check_deadline()
    return pending
