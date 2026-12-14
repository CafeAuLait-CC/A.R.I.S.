"""Read the persisted checks and capture what still protects a natural week's packets."""

import json
from datetime import date, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.apps.composition.shared_day_retention import protect_next_shared_context
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import Contract, DomainError
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.method_handoff import verified_method_predecessor
from aris.modules.lyra.reporting_gap_history_schemas import ReportingGapScanPosition
from aris.modules.lyra.retained_day_source import (
    retained_day_sources_in_transaction,
    unsealed_shared_days_in_transaction,
)
from aris.modules.lyra.retention_ledger_sources import changed_retention_days
from aris.modules.lyra.retention_service import (
    CoverageBuildDependencies,
    TraceRetentionBoundary,
    coverage_build_dependencies_in_transaction,
    reporting_history_position_in_transaction,
    trace_retention_boundaries_in_transaction,
)
from aris.modules.lyra.retention_work_service import (
    RecordingSourceRequirements,
    recording_source_requirements_in_transaction,
)
from aris.modules.lyra.session_occupancy import SessionOccupancyRule
from aris.modules.lyra.trace_consumer_schemas import trace_fingerprint
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    WeeklyEvidenceReview,
)
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.nova.report_correction_maintenance import (
    report_correction_maintenance_in_transaction,
)
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.vega.storage_schemas import (
    MAX_RETENTION_BATCHES,
    ObservedWindowStorage,
    RetentionPrefixPreview,
)
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive

READ_SECONDS = 10


class DailyArrivalPreview(Contract):
    day: date
    observation_start_at: AwareDatetime | None
    observation_end_at: AwareDatetime | None
    archive_read_at: AwareDatetime | None
    archive_through_seq: int | None
    outside_freeze: int | None


class WeeklyRetentionPreview(Contract):
    report_publication: ReportVersionReference | None = None
    revised_days: tuple[date, ...] = Field(default=(), max_length=7)
    unsealed_shared_days: tuple[date, ...] = Field(default=(), max_length=7)
    retained_ledger_changed_days: tuple[date, ...] = Field(default=(), max_length=7)
    protected_shared_detail_ids: tuple[UUID, ...] = Field(default=(), max_length=71)
    pending_corrections: int = Field(default=0, ge=0, le=32)
    node_id: str
    week: date
    start_at: AwareDatetime
    end_at: AwareDatetime
    reviewed: WeeklyEvidenceReview | None = None
    observations: ObservedWindowStorage | None = None
    daily_arrivals: tuple[DailyArrivalPreview, ...] = Field(default=(), max_length=7)
    known_consumers: tuple[TraceRetentionBoundary, ...] = ()
    coverage_builds: CoverageBuildDependencies | None = None
    pending_work: RecordingSourceRequirements | None = None
    maintenance_dependency_fingerprint: str | None = None
    payload_received_before: AwareDatetime | None = None
    successor_report_fingerprint: str | None = None
    replay_protected_before_at: AwareDatetime | None = None
    reporting_history_start_seq: int | None = None
    reporting_history_through_seq: int | None = None
    payload_prefix: RetentionPrefixPreview | None = None
    blockers: tuple[str, ...]
    remaining_checks: tuple[str, ...] = (
        "historical_intermediate_proofs",
        "future_report_after_retirement",
        "other_archive_consumers",
    )
    deletion_enabled: Literal[False] = False

    @property
    def unverified_days(self) -> tuple[date, ...]:
        return (
            tuple(day for day in self.reviewed.pending_days if day not in self.revised_days)
            if self.reviewed
            else ()
        )


def week_retirement_dependency_fingerprint(
    definition: CoverageScheduleDefinition,
    week: date,
    report_fingerprint: str,
    selection_fingerprint: str | None = None,
) -> str:
    """Immutable report binding; moving current cursors are rechecked independently."""
    return trace_fingerprint(
        "verified_week_retirement",
        json.dumps(
            {
                "schedule_id": str(definition.id),
                "definition_fingerprint": definition.fingerprint,
                "week": week.isoformat(),
                "report_fingerprint": report_fingerprint,
                **(
                    {"report_selection_fingerprint": selection_fingerprint}
                    if selection_fingerprint
                    else {}
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )


def _health_checked_prefix(
    prefix: RetentionPrefixPreview, history: ReportingGapScanPosition | None
) -> RetentionPrefixPreview:
    first, last = prefix.first_seq, prefix.through_seq
    if first is None or last is None:
        return prefix
    # The outgoing pair can still be scanned from the durable final point.
    # The incoming pair needs its predecessor to have been scanned already.
    through = (
        int(history.last_report.seq)
        if history is not None and history.first_seq <= max(1, first - 1)
        else first - 1
    )
    if through >= last:
        return prefix
    return RetentionPrefixPreview(
        first_seq=first if through >= first else None,
        through_seq=through if through >= first else None,
        stop_reason="protected_sequence",
        stopped_before_seq=max(first, through + 1),
    )


def preview_week_retention(
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    week: date,
    *,
    successor_definitions: tuple[CoverageScheduleDefinition, ...] = (),
) -> WeeklyRetentionPreview:
    try:
        with schedules.sessions() as db, db.no_autoflush:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            elif db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN"))
            transaction_budget(db, 100, 1000, READ_SECONDS * 1000)
            return week_retention_in_transaction(
                db, schedules, definition, week, successor_definitions=successor_definitions
            )
    except DBAPIError as error:
        raise DomainError(
            database_failure(error), "Retention preview is unavailable", 503
        ) from None


def week_retention_in_transaction(
    db: Session,
    schedules: CoverageScheduleService,
    definition: CoverageScheduleDefinition,
    week: date,
    *,
    successor_definitions: tuple[CoverageScheduleDefinition, ...] = (),
    freeze_ledger: bool = False,
    payload_batches: int = 1,
) -> WeeklyRetentionPreview:
    """Capture the same dependencies while the maintenance owner holds the source lock."""
    definition = CoverageScheduleDefinition.model_validate(definition.model_dump(mode="json"))
    if type(payload_batches) is not int or not 1 <= payload_batches <= MAX_RETENTION_BATCHES:
        raise ValueError("Weekly retirement requires one to four original batches")
    if payload_batches > 1 and (
        not freeze_ledger
        or definition.configuration.trace.continuity.owner_accounting != "independent_users"
    ):
        raise ValueError("Multi-batch retirement requires a locked independent accounting source")
    if not definition.daily_rollups:
        raise ValueError("Retention preview requires a daily coverage schedule")
    period = weekly_report_period(definition.calendar, week)
    config = definition.configuration.trace
    captured = WeeklyRetentionPreview(
        node_id=config.node_id,
        week=week,
        start_at=period.start_at,
        end_at=period.end_at,
        blockers=(),
    )
    now = schedules.clock()
    if now.utcoffset() is None:
        raise ValueError("Retention clock requires a timezone")
    if period.end_at > now:
        return captured.model_copy(update={"blockers": ("week_still_open",)})
    deadline = monotonic() + READ_SECONDS
    try:
        review, report = schedules.evidence_review_in_transaction(db, definition, week)
    except DomainError as error:
        if error.code != "NOT_FOUND":
            raise
        return captured.model_copy(update={"blockers": ("week_report_missing",)})
    boundary = period.end_at
    corrections = report_correction_maintenance_in_transaction(db, definition, report, now=now)
    if definition.session_occupancy:
        boundary -= timedelta(seconds=SessionOccupancyRule().maximum_interruption_seconds)
    replay_before = boundary
    successor_fingerprint = None
    successor_day_sources = None
    # Once the next complete week is checked, earlier raw material is no
    # longer needed for rebuilding that week. Preserve its immutable report
    # and move the replay checkpoint boundary forward independently.
    following_week = week + timedelta(days=7)
    following_period = weekly_report_period(definition.calendar, following_week)
    if following_period.end_at <= now:
        for candidate in _successor_candidates(definition, following_week, successor_definitions):
            try:
                following, following_report = schedules.evidence_review_in_transaction(
                    db, candidate, following_week
                )
            except DomainError as error:
                if error.code != "NOT_FOUND":
                    raise
                continue
            same_source = candidate.configuration == definition.configuration
            if same_source:
                successor_day_sources = candidate, following_report
            if (
                not following.pending_days
                and all(check.checked_at <= now for check in following.checked_days)
                and following_report.created_at <= now
            ):
                if not same_source:
                    # A method change is a successor only through its exact preserved
                    # predecessor. It does not grant permission to ignore any consumer,
                    # pending work or raw-source anchor below.
                    saved = verified_method_predecessor(
                        db,
                        candidate.configuration,
                        UsageLedgerRepository(db).head(config.node_id),
                        now,
                        sessions=schedules.sessions,
                    )
                    if saved.window.configuration != definition.configuration:
                        raise DomainError("CONFLICT", "Successor handoff predecessor differs", 409)
                    successor_day_sources = candidate, following_report
                boundary = period.end_at
                replay_before = following_period.end_at
                if definition.session_occupancy:
                    replay_before -= timedelta(
                        seconds=SessionOccupancyRule().maximum_interruption_seconds
                    )
                successor_fingerprint = following.report_fingerprint
                break
    consumers = trace_retention_boundaries_in_transaction(db, config, replay_before)
    archive = VegaUsageArchive(schedules.sessions)
    scope = UsageArchiveHeadQuery(agent_id=config.agent_id, node_id=config.node_id)
    observations = archive.observed_window_storage_in_transaction(
        db, scope, period.start_at, period.end_at
    )
    reporting_history = reporting_history_position_in_transaction(db, scope)
    builds = coverage_build_dependencies_in_transaction(db, config.node_id)
    pending_work = recording_source_requirements_in_transaction(db, scope, deadline=deadline)
    targets = {target.day: target for target in daily_coverage_targets(definition, week)}
    candidates = {value.source.snapshot_id: value.target for value in corrections.candidates}
    refs = {
        day.snapshot_id: (targets[day.day].query, day.snapshot_fingerprint)
        for day in report.report.days
    }
    for day in corrections.report.days:
        target = targets.get(day.day)
        if target is not None and target.snapshot_id != day.snapshot_id:
            target = candidates.get(day.snapshot_id)
        if target is None or target.snapshot_id != day.snapshot_id:
            raise DomainError("CONFLICT", "Report day differs from its fixed target", 409)
        refs[day.snapshot_id] = target.query, day.snapshot_fingerprint
    sources = retained_day_sources_in_transaction(
        db,
        config.node_id,
        refs,
        include_session_context=definition.session_occupancy is True,
    )
    selected_days = {
        day.day: sources[day.snapshot_id]
        for day in corrections.report.days
        if day.snapshot_id in sources
    }
    freezes = {day: value.freeze for day, value in selected_days.items()}
    changed_days = changed_retention_days(
        db, config.node_id, selected_days, freeze_ledger=freeze_ledger
    )
    if any(freeze.source != scope for freeze in freezes.values()):
        raise DomainError("CONFLICT", "Day archive binding differs", 409)
    original_days = {
        day.day: sources[day.snapshot_id]
        for day in report.report.days
        if day.snapshot_id in sources
    }
    unsealed = unsealed_shared_days_in_transaction(db, original_days.values())
    unsealed_days = tuple(
        day for day, source in original_days.items() if source.snapshot_id in unsealed
    )
    # A durable candidate is bound to specific original and selected days.
    # Leave other prepared or previously selected versions subject to their own review.
    protected_dates = {day for day, old in original_days.items() if old.shared_count}
    protected_details = {
        item.source.snapshot_id
        for item in corrections.day_targets(definition, report)
        if item.target.day in protected_dates
    }
    arrival_counts = dict(
        zip(
            freezes,
            archive.arrivals_outside_freezes_in_transaction(db, tuple(freezes.values())),
            strict=True,
        )
    )
    daily_arrivals = []
    for day in corrections.report.days:
        freeze = freezes.get(day.day)
        daily_arrivals.append(
            DailyArrivalPreview(
                day=day.day,
                observation_start_at=freeze.start_at if freeze else None,
                observation_end_at=freeze.end_at if freeze else None,
                archive_read_at=freeze.read_at if freeze else None,
                archive_through_seq=freeze.through_seq if freeze else None,
                outside_freeze=arrival_counts.get(day.day),
            )
        )
    blockers = []
    if changed_days:
        blockers.append("selected_day_ledger_changed")
    if len(original_days) != len(report.report.days):
        blockers.append("original_daily_sources_missing")
    if unsealed_days:
        blockers.append("historical_shared_cells_unsealed")
    if observations.messages and any(day.retired_unknown for day in original_days.values()):
        blockers.append("retired_shared_source_unverifiable")
    if any(day not in corrections.revised_days for day in review.pending_days):
        blockers.append("unsatisfied_daily_evidence_checks")
    if corrections.active_work_ids:
        blockers.append("report_corrections_in_progress")
    frozen_days_complete = len(freezes) == len(corrections.report.days) and all(
        day.outside_freeze == 0 for day in daily_arrivals
    )
    if observations.late_arrivals and not frozen_days_complete:
        blockers.append("late_arrivals_need_review")
    if all(consumer.consumer_id != config.consumer_id for consumer in consumers):
        blockers.append("missing_recording_consumer")
    if any(day.outside_freeze is None for day in daily_arrivals):
        blockers.append("daily_archive_boundaries_missing")
    if any(day.outside_freeze for day in daily_arrivals):
        blockers.append("packets_outside_daily_freeze")
    received_before = period.end_at
    if observations.late_arrivals and frozen_days_complete:
        # A late receipt is safe only after every relevant packet is included
        # in the exact original or explicitly selected revised day freeze.
        # Receipt equality is included by the freeze's <= boundary; prefix
        # retirement uses a strict < cutoff, hence the one-microsecond successor.
        received_before = max(
            received_before, *(freeze.read_at for freeze in freezes.values())
        ) + timedelta(microseconds=1)
    if builds.builds_without_saved_windows:
        blockers.append("coverage_builds_without_saved_windows")
    if builds.truncated:
        blockers.append("coverage_build_check_incomplete")
    last = observations.last_seq
    prefix = None
    if not blockers and last is not None:
        through = last
        for consumer in consumers:
            if consumer.superseded_by is not None:
                continue
            through = min(
                through,
                consumer.processed_through_seq,
                consumer.replay_after_seq,
            )
            if consumer.earliest_protected_seq is not None:
                through = min(through, consumer.earliest_protected_seq - 1)
        if pending_work.earliest_required_seq is not None:
            through = min(through, pending_work.earliest_required_seq - 1)
        prefix = archive.retention_run_prefix_in_transaction(
            db,
            scope,
            start=period.start_at,
            end=boundary,
            through_seq=through,
            received_before=received_before,
            batches=payload_batches,
        )
        checked_prefix = _health_checked_prefix(prefix, reporting_history)
        if checked_prefix != prefix:
            blockers.append("reporting_history_not_scanned")
            prefix = checked_prefix
        if config.continuity.owner_accounting == "exclusive":
            protected = protect_next_shared_context(
                db, archive, scope, prefix, period.end_at, successor_day_sources
            )
            if protected != prefix:
                blockers.append("successor_shared_context")
                prefix = protected
    if last is not None:
        if (
            pending_work.earliest_required_seq is not None
            and last >= pending_work.earliest_required_seq
        ):
            blockers.append("pending_recording_or_retained_build_source")
        protecting = tuple(c for c in consumers if c.superseded_by is None)
        if any(last > consumer.processed_through_seq for consumer in protecting):
            blockers.append("unprocessed_packets")
        if any(last > consumer.replay_after_seq for consumer in protecting):
            blockers.append("week_overlaps_required_source")
        if any(
            consumer.active_protected_seq is not None and last >= consumer.active_protected_seq
            for consumer in protecting
        ):
            blockers.append("active_trace_or_open_run")
        if any(
            consumer.checkpoint_protected_seq is not None
            and last >= consumer.checkpoint_protected_seq
            for consumer in protecting
        ):
            blockers.append("checkpoint_replay_anchor")
    if monotonic() >= deadline:
        raise DomainError("RETRYABLE_DATABASE_ERROR", "Retention preview timed out", 503)
    return captured.model_copy(
        update={
            "reviewed": review,
            "unsealed_shared_days": unsealed_days,
            "retained_ledger_changed_days": changed_days,
            "protected_shared_detail_ids": tuple(sorted(protected_details)),
            "observations": observations,
            "daily_arrivals": tuple(daily_arrivals),
            "known_consumers": consumers,
            "coverage_builds": builds,
            "pending_work": pending_work,
            "maintenance_dependency_fingerprint": week_retirement_dependency_fingerprint(
                definition,
                week,
                review.report_fingerprint,
                corrections.publication.fingerprint if corrections.publication else None,
            ),
            "report_publication": corrections.publication,
            "revised_days": tuple(sorted(corrections.revised_days)),
            "pending_corrections": len(corrections.active_work_ids),
            "payload_received_before": received_before,
            "successor_report_fingerprint": successor_fingerprint,
            "replay_protected_before_at": replay_before,
            "reporting_history_start_seq": (
                reporting_history.first_seq if reporting_history else None
            ),
            "reporting_history_through_seq": (
                int(reporting_history.last_report.seq) if reporting_history else None
            ),
            "payload_prefix": prefix,
            "blockers": tuple(blockers),
        }
    )


def _successor_candidates(
    definition: CoverageScheduleDefinition,
    week: date,
    alternatives: tuple[CoverageScheduleDefinition, ...],
) -> tuple[CoverageScheduleDefinition, ...]:
    """Only explicit calendars with the exact same source and reporting semantics."""
    if len(alternatives) > 8:
        raise ValueError("Retention successor calendars exceed their explicit budget")
    values = {definition.id: definition}
    for candidate in alternatives:
        candidate = CoverageScheduleDefinition.model_validate(candidate.model_dump(mode="json"))
        previous = values.get(candidate.id)
        if previous is not None and previous != candidate:
            raise ValueError("Retention successor calendar ID has different content")
        values[candidate.id] = candidate
    if len(values) > 8:
        raise ValueError("Retention successor calendars exceed their explicit budget")
    calendar = definition.calendar.model_dump(exclude={"namespace", "first_week"})
    return tuple(
        candidate
        for candidate in values.values()
        if (
            candidate.configuration == definition.configuration
            or _explicit_method_successor(definition, candidate, week)
        )
        and candidate.daily_rollups == definition.daily_rollups
        and candidate.session_occupancy == definition.session_occupancy
        and candidate.calendar.first_week <= week
        and candidate.calendar.model_dump(exclude={"namespace", "first_week"}) == calendar
    )


def _explicit_method_successor(
    previous: CoverageScheduleDefinition, candidate: CoverageScheduleDefinition, week: date
) -> bool:
    """Only the configured one-hop method handoff can bridge different sources.

    This is candidate selection, not verification or deletion authorization.
    The stored predecessor and every original retention guard are checked in
    the same transaction after the following week's seven days are verified.
    """
    old, new = previous.configuration, candidate.configuration
    handoff = new.handoff
    if handoff is None:
        return False
    following = weekly_report_period(previous.calendar, week)
    return (
        old.handoff is None
        and old.trace.continuity.owner_accounting == "exclusive"
        and new.trace.continuity.owner_accounting == "independent_users"
        and handoff.predecessor_configuration_fingerprint == old.fingerprint
        and handoff.predecessor_posting_configuration_fingerprint == old.recording.fingerprint
        and handoff.predecessor_timing_fingerprint == old.recording.timing_fingerprint
        and (old.trace.agent_id, old.trace.node_id) == (new.trace.agent_id, new.trace.node_id)
        and old.gpu_uuids == new.gpu_uuids
        and handoff.prefix_start_at <= following.start_at
        and following.start_at <= handoff.cutover.compute_observed_at < following.end_at
    )
