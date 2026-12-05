"""Select official saved report days before Lyra closes their source ledger range."""

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.daily_aggregate_schemas import (
    DailyAggregateDayReference,
    VerifiedDailyAggregateWeek,
)
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.report_correction_maintenance import (
    report_correction_maintenance_in_transaction,
)


def authoritative_closed_days(
    db: Session,
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    proof: VerifiedDailyAggregateWeek,
) -> tuple[DailyAggregateDayReference, ...]:
    if (
        proof.plan.plan_id != definition.id
        or proof.plan.definition_fingerprint != definition.fingerprint
        or (proof.plan.source.agent_id, proof.plan.source.node_id)
        != (definition.configuration.trace.agent_id, definition.configuration.trace.node_id)
        or proof.plan.timezone != definition.calendar.timezone
    ):
        raise DomainError("CONFLICT", "Closed ledger report plan differs", 409)
    _, original = schedules.evidence_review_in_transaction(db, definition, proof.week)
    if original.fingerprint != proof.report_fingerprint:
        raise DomainError("CONFLICT", "Closed ledger original report differs", 409)
    inventory = report_correction_maintenance_in_transaction(
        db, definition, original, now=schedules.clock()
    )
    if inventory.active_work_ids:
        raise DomainError(
            "CLOSED_REPORT_REVISION_PENDING", "A report revision is still active", 409
        )
    if len(inventory.report.days) != 7:
        raise DomainError("CONFLICT", "Official report does not contain seven daily sources", 409)
    result = []
    for day in inventory.report.days:
        matches = tuple(
            ref
            for ref in proof.days
            if ref.day == day.day
            and ref.snapshot_id == day.snapshot_id
            and ref.snapshot_fingerprint == day.snapshot_fingerprint
            and ref.source_summary_fingerprint == day.rollup_fingerprint
        )
        if len(matches) != 1:
            raise DomainError("CONFLICT", "Official daily source has no verified aggregate", 409)
        result.append(matches[0])
    return tuple(result)
