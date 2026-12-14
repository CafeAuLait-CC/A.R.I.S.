"""One exact batch from a verified closed week; never blanket age-based deletion."""

from datetime import date
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.apps.composition.weekly_retention import (
    READ_SECONDS,
    WeeklyRetentionPreview,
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
from aris.modules.vega.archive_guard_service import (
    lock_archive_retirement_in_transaction,
    try_lock_archive_retirement_in_transaction,
)
from aris.modules.vega.payload_retirement_schemas import (
    PayloadRetirementContext,
    PayloadRetirementReceipt,
    PayloadRetirementRequest,
)
from aris.modules.vega.payload_retirement_service import VegaPayloadMaintenance
from aris.modules.vega.storage_schemas import MAX_RETENTION_BATCHES
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery, UsageArchiveQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive

# These limit a safe prefix; they are not permission to discard the rest of a week.
PREFIX_LIMITS = frozenset(
    {
        "unprocessed_packets",
        "successor_shared_context",
        "week_overlaps_required_source",
        "active_trace_or_open_run",
        "checkpoint_replay_anchor",
        "reporting_history_not_scanned",
        "pending_recording_or_retained_build_source",
    }
)


class RetireVerifiedWeek(Contract):
    expected_report_selection_fingerprint: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )
    week: date
    expected_report_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    batch: PayloadRetirementRequest


def prepare_verified_week_batch(
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    week: date,
) -> RetireVerifiedWeek:
    """Capture one exact original prefix; execution rechecks every current dependency."""
    definition = CoverageScheduleDefinition.model_validate(definition.model_dump(mode="json"))
    if not schedules.enabled or not definition.daily_rollups:
        raise DomainError("WEEKLY_COVERAGE_NOT_CONFIGURED", "Weekly maintenance is paused", 503)
    deadline = monotonic() + READ_SECONDS
    try:
        with schedules.sessions() as db, db.no_autoflush:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            elif db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN"))
            transaction_budget(db, 100, 1000, READ_SECONDS * 1000)
            captured = week_retention_in_transaction(db, schedules, definition, week)
            result = _request_from_capture(db, schedules, definition, week, captured)
            if monotonic() >= deadline:
                raise DomainError("RETRYABLE_DATABASE_ERROR", "Batch preparation timed out", 503)
            return result
    except DBAPIError as error:
        raise DomainError(
            database_failure(error), "Verified week batch preparation is unavailable", 503
        ) from None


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
        definition,
        request.week,
        request.expected_report_fingerprint,
        request.expected_report_selection_fingerprint,
    )
    batch = request.batch
    if (
        batch.source != source
        or batch.before < period.end_at
        or batch.dependency_fingerprint != dependency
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
            captured = week_retention_in_transaction(
                db, schedules, definition, request.week, freeze_ledger=True
            )
            prefix, reviewed = captured.payload_prefix, captured.reviewed
            if (
                reviewed is None
                or reviewed.report_fingerprint != request.expected_report_fingerprint
                or captured.unverified_days
                or captured.maintenance_dependency_fingerprint != dependency
                or batch.before != (captured.payload_received_before or captured.end_at)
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


def _request_from_capture(
    db: Session,
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    week: date,
    captured: WeeklyRetentionPreview,
) -> RetireVerifiedWeek:
    prefix, reviewed = captured.payload_prefix, captured.reviewed
    dependency = captured.maintenance_dependency_fingerprint
    if (
        reviewed is None
        or captured.unverified_days
        or dependency is None
        or set(captured.blockers) - PREFIX_LIMITS
        or prefix is None
        or prefix.first_seq is None
        or prefix.through_seq is None
    ):
        raise DomainError(
            "CONFLICT", "No verified consecutive payload batch is currently eligible", 409
        )
    config = definition.configuration.trace
    source = UsageArchiveHeadQuery(agent_id=config.agent_id, node_id=config.node_id)
    page = VegaUsageArchive(
        schedules.sessions, clock=schedules.clock
    ).reporting_page_in_transaction(
        db,
        UsageArchiveQuery(
            **source.model_dump(),
            after_seq=prefix.first_seq - 1,
            through_seq=prefix.through_seq,
        ),
    )
    if not page.reports or page.missing_seq is not None:
        raise DomainError("CONFLICT", "The selected source prefix is incomplete", 409)
    batch = PayloadRetirementRequest(
        id=UUID(int=0),
        source=source,
        before=captured.payload_received_before or captured.end_at,
        dependency_fingerprint=dependency,
        reports=page.reports,
    )
    batch = batch.model_copy(
        update={"id": uuid5(NAMESPACE_URL, "aris:verified-week-retirement:" + batch.fingerprint)}
    )
    return RetireVerifiedWeek(
        week=week,
        expected_report_fingerprint=reviewed.report_fingerprint,
        batch=batch,
        expected_report_selection_fingerprint=captured.report_publication.fingerprint
        if captured.report_publication
        else None,
    )


class NextVerifiedWeekRetirement(Contract):
    state: str = Field(pattern=r"^(retired|waiting|complete)$")
    preview: WeeklyRetentionPreview
    receipts: tuple[PayloadRetirementReceipt, ...] = Field(
        default=(), max_length=MAX_RETENTION_BATCHES
    )

    @property
    def receipt(self) -> PayloadRetirementReceipt | None:
        """The final actual prefix; a default single-batch caller gets its sole receipt."""
        return self.receipts[-1] if self.receipts else None

    @property
    def retired_payloads(self) -> int:
        return sum(receipt.retired_payloads for receipt in self.receipts)

    @model_validator(mode="after")
    def actual_retirement(self) -> "NextVerifiedWeekRetirement":
        if (self.state == "retired") != bool(self.receipts):
            raise ValueError("Next-batch outcome differs from its receipt")
        for previous, current in zip(self.receipts, self.receipts[1:], strict=False):
            if previous.source != current.source or previous.through_seq + 1 != current.first_seq:
                raise ValueError("Retirement receipts must form one consecutive source prefix")
        return self


def retire_next_verified_week_batch(
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    context: PayloadRetirementContext,
    *,
    week: date,
    expected_report_fingerprint: str,
    successor_definitions: tuple[CoverageScheduleDefinition, ...] = (),
    max_batches: int = 1,
) -> NextVerifiedWeekRetirement:
    """Select one bounded prefix and retire its original batches under the same locks."""
    definition = CoverageScheduleDefinition.model_validate(definition.model_dump(mode="json"))
    context = PayloadRetirementContext.model_validate(context.model_dump(mode="json"))
    if not schedules.enabled or not definition.daily_rollups:
        raise DomainError("WEEKLY_COVERAGE_NOT_CONFIGURED", "Weekly maintenance is paused", 503)
    if type(max_batches) is not int or not 1 <= max_batches <= MAX_RETENTION_BATCHES:
        raise ValueError("Automatic retirement requires one to four original batches")
    if definition.configuration.trace.continuity.owner_accounting != "independent_users":
        max_batches = 1
    config = definition.configuration.trace
    source = UsageArchiveHeadQuery(agent_id=config.agent_id, node_id=config.node_id)
    try:
        with schedules.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            elif db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            transaction_budget(db, 1000, 3000, 30000)
            try_lock_archive_retirement_in_transaction(db, source)
            lock_pending_recording_retirement_in_transaction(db)
            yield_at = monotonic() + 6
            captured = week_retention_in_transaction(
                db,
                schedules,
                definition,
                week,
                successor_definitions=successor_definitions,
                freeze_ledger=True,
                payload_batches=max_batches,
            )
            reviewed, prefix = captured.reviewed, captured.payload_prefix
            if reviewed is None or reviewed.report_fingerprint != expected_report_fingerprint:
                raise DomainError("CONFLICT", "Automatic retirement report binding differs", 409)
            if captured.unverified_days or set(captured.blockers) - PREFIX_LIMITS:
                return NextVerifiedWeekRetirement(state="waiting", preview=captured)
            if captured.observations is not None and captured.observations.messages == 0:
                return NextVerifiedWeekRetirement(state="complete", preview=captured)
            if prefix is None or prefix.first_seq is None or prefix.through_seq is None:
                return NextVerifiedWeekRetirement(state="waiting", preview=captured)
            current = captured
            receipts = []
            maintenance = VegaPayloadMaintenance(schedules.sessions)
            for _ in range(max_batches):
                request = _request_from_capture(db, schedules, definition, week, current)
                receipt = maintenance.retire_in_transaction(db, context, request.batch)
                receipts.append(receipt)
                if receipt.through_seq >= prefix.through_seq or monotonic() >= yield_at:
                    break
                current = captured.model_copy(
                    update={
                        "payload_prefix": prefix.model_copy(
                            update={"first_seq": receipt.through_seq + 1}
                        )
                    }
                )
            commit_owned_transaction(db)
            return NextVerifiedWeekRetirement(
                state="retired", preview=captured, receipts=tuple(receipts)
            )
    except DBAPIError as error:
        raise DomainError(
            database_failure(error), "Automatic week retirement is unavailable", 503
        ) from None
