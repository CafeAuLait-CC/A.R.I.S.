"""One exact batch from a verified closed week; never blanket age-based deletion."""

from datetime import date

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aris.apps.composition.weekly_retention import (
    week_retention_in_transaction,
    week_retirement_dependency_fingerprint,
)
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import Contract, DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.retention_capture_service import (
    lock_pending_recording_retirement_in_transaction,
)
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.vega.archive_guard_service import lock_archive_retirement_in_transaction
from aris.modules.vega.payload_retirement_schemas import (
    PayloadRetirementContext,
    PayloadRetirementReceipt,
    PayloadRetirementRequest,
)
from aris.modules.vega.payload_retirement_service import VegaPayloadMaintenance
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery

# These limit a safe prefix; they are not permission to discard the rest of a week.
PREFIX_LIMITS = frozenset(
    {
        "unprocessed_packets",
        "week_overlaps_required_source",
        "active_trace_or_open_run",
        "checkpoint_replay_anchor",
        "reporting_history_not_scanned",
        "pending_recording_or_retained_build_source",
    }
)


class RetireVerifiedWeek(Contract):
    week: date
    expected_report_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    batch: PayloadRetirementRequest


def retire_verified_week_batch(
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    context: PayloadRetirementContext,
    request: RetireVerifiedWeek,
) -> PayloadRetirementReceipt:
    """Current dependency checks and the exact source replacement commit together."""
    definition = CoverageScheduleDefinition.model_validate(definition.model_dump(mode="json"))
    request = RetireVerifiedWeek.model_validate(request.model_dump(mode="json"))
    context = PayloadRetirementContext.model_validate(context.model_dump(mode="json"))
    if not schedules.enabled or not definition.daily_rollups:
        raise DomainError("WEEKLY_COVERAGE_NOT_CONFIGURED", "Weekly maintenance is paused", 503)
    period = weekly_report_period(definition.calendar, request.week)
    config = definition.configuration.trace
    source = UsageArchiveHeadQuery(agent_id=config.agent_id, node_id=config.node_id)
    dependency = week_retirement_dependency_fingerprint(
        definition, request.week, request.expected_report_fingerprint
    )
    batch = request.batch
    if (batch.source, batch.before, batch.dependency_fingerprint) != (
        source,
        period.end_at,
        dependency,
    ):
        raise DomainError("CONFLICT", "Retirement batch differs from the selected week", 409)
    maintenance = VegaPayloadMaintenance(schedules.sessions)
    try:
        with schedules.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            elif db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            transaction_budget(db, 1000, 3000, 30000)
            lock_archive_retirement_in_transaction(db, source)
            lock_pending_recording_retirement_in_transaction(db)
            completed = maintenance.completed_in_transaction(db, context, batch)
            if completed is not None:
                return completed
            captured = week_retention_in_transaction(db, schedules, definition, request.week)
            prefix, reviewed = captured.payload_prefix, captured.reviewed
            if (
                reviewed is None
                or reviewed.report_fingerprint != request.expected_report_fingerprint
                or reviewed.pending_days
                or captured.maintenance_dependency_fingerprint != dependency
                or set(captured.blockers) - PREFIX_LIMITS
                or prefix is None
                or prefix.first_seq != batch.reports[0].seq
                or prefix.through_seq is None
                or batch.reports[-1].seq > prefix.through_seq
            ):
                raise DomainError(
                    "CONFLICT",
                    "Week evidence or current source dependencies prevent retirement",
                    409,
                )
            receipt = maintenance.retire_in_transaction(db, context, batch)
            commit_owned_transaction(db)
            return receipt
    except DBAPIError as error:
        raise DomainError(
            database_failure(error), "Verified week maintenance is unavailable", 503
        ) from None
