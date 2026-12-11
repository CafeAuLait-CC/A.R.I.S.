"""Recheck the published week's source gates before expiring one saved day."""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.verified_week_retention import PREFIX_LIMITS
from aris.apps.composition.weekly_retention import week_retention_in_transaction
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.day_detail_schemas import (
    DayDetailMaintenanceContext,
    DayDetailRetirementResult,
    DayDetailTarget,
)
from aris.modules.lyra.day_detail_service import DayDetailMaintenance
from aris.modules.lyra.retention_capture_service import (
    lock_pending_recording_retirement_in_transaction,
)
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.report_correction_maintenance import (
    report_correction_maintenance_in_transaction,
)
from aris.modules.nova.shared_week_candidates import reviewed_shared_detail_ids_in_transaction
from aris.modules.vega.archive_guard_service import lock_archive_retirement_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


def retire_verified_day_detail(
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    maintenance: DayDetailMaintenance,
    context: DayDetailMaintenanceContext,
    target: DayDetailTarget,
    *,
    transaction_timeout_ms: int,
    successor_definitions: tuple[CoverageScheduleDefinition, ...] = (),
) -> DayDetailRetirementResult:
    if maintenance.sessions.kw.get("bind") is not schedules.sessions.kw.get("bind"):
        raise ValueError("Day detail retirement requires the reporting database")
    trace = definition.configuration.trace
    source = UsageArchiveHeadQuery(agent_id=trace.agent_id, node_id=trace.node_id)
    try:
        with schedules.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            elif db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            transaction_budget(db, 1000, 3000, transaction_timeout_ms)
            lock_archive_retirement_in_transaction(db, source)
            lock_pending_recording_retirement_in_transaction(db)
            captured = week_retention_in_transaction(
                db,
                schedules,
                definition,
                target.week,
                successor_definitions=successor_definitions,
                freeze_ledger=True,
            )
            _, original = schedules.evidence_review_in_transaction(db, definition, target.week)
            corrections = report_correction_maintenance_in_transaction(
                db, definition, original, now=schedules.clock()
            )
            allowed = any(
                (
                    item.target.plan_id,
                    item.target.snapshot_id,
                    item.source.snapshot_fingerprint,
                    item.source.rollup_fingerprint,
                )
                == (
                    target.build_plan_id,
                    target.snapshot_id,
                    target.expected_snapshot_fingerprint,
                    target.expected_rollup_fingerprint,
                )
                for item in corrections.day_targets(definition, original)
            )
            review = captured.reviewed
            if (
                not allowed
                or target.node_id != source.node_id
                or review is None
                or review.report_fingerprint != target.expected_report_fingerprint
                or captured.unverified_days
                or set(captured.blockers) - PREFIX_LIMITS
                or captured.observations is None
                or captured.observations.messages != 0
            ):
                raise DomainError("CONFLICT", "Week source maintenance is not complete", 409)
            if target.snapshot_id in captured.protected_shared_detail_ids:
                reviewed_details = reviewed_shared_detail_ids_in_transaction(
                    db, definition, original, now=schedules.clock()
                )
                required = {target.snapshot_id}
                original_day = next(
                    (day for day in original.report.days if day.snapshot_id == target.snapshot_id),
                    None,
                )
                if original_day is not None:
                    # Recomputing a prepared ordinary correction with the sealed
                    # shared use needs this same original and that candidate's body.
                    required.update(
                        candidate.source.snapshot_id
                        for candidate in corrections.candidates
                        if candidate.source.day == original_day.day
                    )
                if not required.issubset(reviewed_details):
                    raise DomainError(
                        "SHARED_DAY_DETAIL_REQUIRED",
                        "Shared report revision still requires this day detail",
                        409,
                    )
            result = maintenance.retire_in_transaction(
                db, context, target, checked_shared_source=target.snapshot_id
            )
            commit_owned_transaction(db)
            return result
    except DBAPIError as error:
        raise DomainError(
            database_failure(error), "Day detail maintenance is unavailable", 503
        ) from None
