"""A closed, provably insufficient remainder cannot create measured usage."""

import json

from aris.core.events import DomainEvent
from aris.core.time import utc
from aris.modules.lyra.residency_layout import plan_residency_windows
from aris.modules.lyra.stable_dispatch_schemas import StableDispatchState
from aris.modules.lyra.stable_window_plan_schemas import StoredStableWindowPlan


def terminal_insufficient_layout(
    plan: StoredStableWindowPlan,
    attempt: StableDispatchState | None,
    event: DomainEvent | None,
) -> bool:
    """Keep the original plan and failure; only release its impossible raw-source claim."""
    if attempt is None or event is None:
        return False
    try:
        plan = StoredStableWindowPlan.model_validate(plan.model_dump())
        attempt = StableDispatchState.model_validate(attempt.model_dump())
        expected_payload = {
            "layout_key": plan.key,
            "version": attempt.version,
            "plan_version": plan.version,
            "failures": attempt.failures,
            "code": attempt.last_error_code,
            "available_at": attempt.available_at.isoformat(),
            "quota_usage_available": False,
        }
        if (
            plan.witness.state_at_record != "closed"
            or not attempt.blocked
            or attempt.key != plan.key
            or attempt.observed_plan_version != plan.version
            or attempt.updated_at < plan.updated_at
            or attempt.last_error_code != "USAGE_NEEDS_REVIEW"
            or event.event_id != str(attempt.event_id)
            or event.event_type != "lyra.usage.stable_dispatch.blocked"
            or event.actor != "system:lyra"
            or event.event_version != 1
            or event.aggregate_type != "stable_dispatch_attempt"
            or event.aggregate_id != plan.key
            or event.aggregate_version != attempt.version
            or event.causation_id != str(plan.event_id)
            or utc(event.occurred_at) != attempt.updated_at
            or utc(event.recorded_at) != attempt.updated_at
            or json.dumps(event.payload, sort_keys=True, allow_nan=False)
            != json.dumps(expected_payload, sort_keys=True, allow_nan=False)
        ):
            return False
        remaining = plan.page.total_planned_windows - plan.next_window
        if not 1 <= remaining <= 8:
            return False
        page = plan_residency_windows(
            plan.witness, plan.method, first_window=plan.next_window, limit=8
        )
        if len(page.windows) != remaining:
            return False
        run, formation = plan.witness.parent_run, plan.witness.formation
        return (
            run.intervals < formation.minimum_intervals
            or run.observed_microseconds < formation.minimum_duration_seconds * 1_000_000
            or all(
                window.original.through_interval - window.original.after_interval
                < formation.minimum_intervals
                for window in page.windows
            )
        )
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def terminal_insufficient_parent(
    plan: StoredStableWindowPlan,
    attempt: StableDispatchState | None,
    event: DomainEvent | None,
) -> bool:
    """Narrow form independently enforceable by the retired-body SQL guards."""
    if not terminal_insufficient_layout(plan, attempt, event):
        return False
    run, formation = plan.witness.parent_run, plan.witness.formation
    return (
        run.intervals < formation.minimum_intervals
        or run.observed_microseconds < formation.minimum_duration_seconds * 1_000_000
    )
