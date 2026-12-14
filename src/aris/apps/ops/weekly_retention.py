"""Explicitly enabled, event-driven verified-week maintenance; no OS autostart."""

import argparse
import json
import signal
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event, Lock
from uuid import UUID

from pydantic import Field, JsonValue, SecretStr, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
from aris.apps.composition.weekly_retention_workflow import WeeklyRetentionWorkflow
from aris.apps.ops.identity import read_private
from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.core.db_wakeup import DatabaseWorkListener
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.week_retention_work_service import WeekRetentionWorkService
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService


class WeeklyRetentionConfig(AccessContract):
    enabled: bool = Field(default=False, strict=True)
    database_url: SecretStr = Field(min_length=1, repr=False)
    plans: tuple[CoverageScheduleDefinition, ...] = Field(min_length=1, max_length=8)
    lease_seconds: int = Field(default=600, ge=60, le=1800, strict=True)
    retry_seconds: int = Field(default=60, ge=1, le=3600, strict=True)
    transaction_timeout_ms: int = Field(default=30000, ge=1000, le=300000, strict=True)
    max_steps_per_tick: int = Field(default=8, ge=1, le=64, strict=True)
    day_details_enabled: bool = Field(default=False, strict=True)
    keep_complete_detail_weeks: int = Field(default=1, ge=1, le=52, strict=True)
    derivation_artifacts_enabled: bool = Field(default=False, strict=True)
    acceptance_artifacts_enabled: bool = Field(default=False, strict=True)
    trace_artifacts_enabled: bool = Field(default=False, strict=True)
    segment_artifacts_enabled: bool = Field(default=False, strict=True)
    legacy_window_details_enabled: bool = Field(default=False, strict=True)
    ledger_operation_artifacts_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    ledger_entry_artifacts_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    daily_aggregate_artifacts_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    ledger_prefix_rows_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )

    normal_progress_logs_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    derivation_progress_logs_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    enqueued_progress_logs_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    closed_layout_logs_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    enqueued_progress_layout_method: StableResidencyLayoutMethod | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    trace_capsule_details_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )

    empty_trace_positions_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )

    pipeline_batch_rows_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )

    coverage_progress_logs_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    coverage_day_details_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )

    prepared_progress_logs_enabled: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )

    @model_validator(mode="after")
    def explicit_maintenance_scope(self) -> "WeeklyRetentionConfig":
        try:
            url = make_url(self.database_url.get_secret_value())
        except ArgumentError:
            raise ValueError("Weekly retention database URL is invalid") from None
        if (
            url.drivername not in {"postgresql+psycopg", "sqlite+pysqlite"}
            or not url.database
            or url.database == ":memory:"
            or len({plan.id for plan in self.plans}) != len(self.plans)
            or any(not plan.daily_rollups for plan in self.plans)
            or self.lease_seconds * 1000 <= self.transaction_timeout_ms + 45000
            or (self.derivation_artifacts_enabled and not self.day_details_enabled)
            or (self.acceptance_artifacts_enabled and not self.derivation_artifacts_enabled)
            or (self.trace_artifacts_enabled and not self.acceptance_artifacts_enabled)
            or (self.segment_artifacts_enabled and not self.trace_artifacts_enabled)
            or (self.legacy_window_details_enabled and not self.segment_artifacts_enabled)
            or (self.ledger_operation_artifacts_enabled and not self.derivation_artifacts_enabled)
            or (self.ledger_entry_artifacts_enabled and not self.derivation_artifacts_enabled)
            or (
                self.ledger_prefix_rows_enabled
                and not (
                    self.daily_aggregate_artifacts_enabled
                    and self.ledger_entry_artifacts_enabled
                    and self.ledger_operation_artifacts_enabled
                )
            )
            or (self.normal_progress_logs_enabled and not self.ledger_prefix_rows_enabled)
            or (
                self.derivation_progress_logs_enabled
                and not (self.ledger_prefix_rows_enabled and self.segment_artifacts_enabled)
            )
            or (
                self.trace_capsule_details_enabled
                and not (self.ledger_prefix_rows_enabled and self.segment_artifacts_enabled)
            )
            or (self.pipeline_batch_rows_enabled and not self.trace_capsule_details_enabled)
            or (self.empty_trace_positions_enabled and not self.trace_capsule_details_enabled)
            or (self.prepared_progress_logs_enabled and not self.pipeline_batch_rows_enabled)
            or (
                self.enqueued_progress_logs_enabled
                and not (
                    self.ledger_prefix_rows_enabled
                    and self.segment_artifacts_enabled
                    and self.enqueued_progress_layout_method is not None
                )
            )
            or (
                self.closed_layout_logs_enabled
                and not (
                    self.enqueued_progress_logs_enabled and self.derivation_progress_logs_enabled
                )
            )
            or (self.daily_aggregate_artifacts_enabled and not self.day_details_enabled)
        ):
            raise ValueError("Weekly retention requires bounded explicit published-day plans")
        return self


class WeeklyRetentionRunner:
    def __init__(self, workflow: WeeklyRetentionWorkflow, *, max_steps: int = 8) -> None:
        if type(max_steps) is not int or not 1 <= max_steps <= 64:
            raise ValueError("Retention drain requires a bounded step count")
        self.workflow, self.max_steps = workflow, max_steps
        self.work, self.clock = workflow.work, workflow.schedules.clock
        self.wakeup = Event()
        self.listener: DatabaseWorkListener | None = None

    def notify(self) -> None:
        self.workflow.prepared_logs.retry_notified()
        self.wakeup.set()

    def drain(
        self, stopping: Callable[[], bool] = lambda: False
    ) -> tuple[dict[str, JsonValue], datetime | None]:
        discovered, more = self.workflow.discover()
        progressed = completed = failed = retired = compacted = proofs = details = detail_bytes = 0
        waiting: set[str] = set()
        for _ in range(self.max_steps):
            if stopping():
                break
            result = self.work.run_once(self.workflow)
            if result.state == "idle":
                break
            if result.state == "completed":
                self.workflow.coverage_days.dependencies_completed()
            progressed += result.state in {"ready", "completed"}
            completed += result.state == "completed"
            failed += result.state in {"failed", "lost_claim"}
            if result.state == "waiting" and result.reason is not None:
                waiting.add(result.reason)
            values = tuple(
                result.detail.get(key)
                for key in (
                    "retired_payloads",
                    "compacted_receipts",
                    "retired_steps",
                    "retired_day_details",
                    "retired_detail_bytes",
                )
            )
            retired += values[0] if type(values[0]) is int else 0
            compacted += values[1] if type(values[1]) is int else 0
            proofs += values[2] if type(values[2]) is int else 0
            details += values[3] if type(values[3]) is int else 0
            detail_bytes += values[4] if type(values[4]) is int else 0
        else:
            more = True
        journal = self.workflow.derivation_artifacts
        journal_discovered = journal.discover()
        journal_retired = journal_removed = journal_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = journal.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            journal_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            journal_removed += value if type(value) is int else 0
            journal_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= journal_discovered == 8
        journal_failed = max(journal_failed, journal.failed_count())
        operations = self.workflow.ledger_operation_artifacts
        operation_discovered = operations.discover()
        operation_retired = operation_removed = operation_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = operations.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            operation_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            operation_removed += value if type(value) is int else 0
            operation_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= operation_discovered == 8
        operation_failed = max(operation_failed, operations.failed_count())
        operation_stats: dict[str, JsonValue] = (
            {
                "discovered_ledger_operation_weeks": operation_discovered,
                "retired_ledger_operation_bodies": operation_retired,
                "removed_ledger_operation_bytes": operation_removed,
                "failed_ledger_operation_weeks": operation_failed,
            }
            if operations.enabled
            else {}
        )
        entries = self.workflow.ledger_entry_artifacts
        entry_discovered = entries.discover()
        entry_retired = entry_removed = entry_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = entries.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            entry_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            entry_removed += value if type(value) is int else 0
            entry_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= entry_discovered == 8
        entry_failed = max(entry_failed, entries.failed_count())
        entry_stats: dict[str, JsonValue] = (
            {
                "discovered_ledger_entry_weeks": entry_discovered,
                "retired_ledger_entry_bodies": entry_retired,
                "removed_ledger_entry_bytes": entry_removed,
                "failed_ledger_entry_weeks": entry_failed,
            }
            if entries.enabled
            else {}
        )
        aggregates = self.workflow.daily_aggregate_artifacts
        aggregate_discovered = aggregates.discover()
        aggregate_retired = aggregate_removed = aggregate_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = aggregates.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            aggregate_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            aggregate_removed += value if type(value) is int else 0
            aggregate_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= aggregate_discovered == 8
        aggregate_failed = max(aggregate_failed, aggregates.failed_count())
        aggregate_stats: dict[str, JsonValue] = (
            {
                "discovered_daily_aggregate_weeks": aggregate_discovered,
                "retired_daily_rollup_details": aggregate_retired,
                "net_removed_daily_rollup_bytes": aggregate_removed,
                "failed_daily_aggregate_weeks": aggregate_failed,
            }
            if aggregates.enabled
            else {}
        )
        closed = self.workflow.closed_ledger
        closed_discovered = closed.discover()
        closed_entries = closed_operations = 0
        closed_diagnostics: list[JsonValue] = []
        for _ in range(self.max_steps):
            if stopping():
                break
            current = closed.step()
            if current["state"] in {"idle", "disabled"}:
                break
            if current["state"] == "completed":
                self.workflow.coverage_days.dependencies_completed()
            closed_diagnostic = current.get("diagnostic")
            if isinstance(closed_diagnostic, dict):
                closed_diagnostics.append(closed_diagnostic)
            value = current.get("retired_entries", 0)
            closed_entries += value if type(value) is int else 0
            value = current.get("retired_operations", 0)
            closed_operations += value if type(value) is int else 0
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= closed_discovered == 8
        closed_stats: dict[str, JsonValue] = (
            {
                "discovered_closed_ledger_weeks": closed_discovered,
                "retired_ledger_entry_rows": closed_entries,
                "retired_ledger_operation_rows": closed_operations,
                "failed_closed_ledger_weeks": closed.failed_count(),
            }
            if closed.enabled
            else {}
        )
        if closed.enabled and closed_diagnostics:
            closed_stats["closed_ledger_diagnostics"] = closed_diagnostics
        progress_logs = self.workflow.progress_logs
        progress_discovered = progress_logs.discover()
        progress_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            progress_current = progress_logs.run_once()
            if progress_current["state"] == "idle":
                break
            value = progress_current.get("rows", 0)
            progress_rows += value if type(value) is int else 0
            if progress_current["state"] in {"waiting", "failed"}:
                reason = progress_current.get("reason")
                if isinstance(reason, str):
                    waiting.add(reason)
                break
        else:
            more = True
        progress_stats: dict[str, JsonValue] = (
            {
                "retired_normal_progress_rows": progress_rows,
                "discovered_progress_scopes": progress_discovered,
                "failed_progress_scopes": progress_logs.failed_count(),
            }
            if progress_logs.enabled
            else {}
        )
        acceptances = self.workflow.acceptance_artifacts
        acceptance_discovered = acceptances.discover()
        acceptance_retired = acceptance_removed = acceptance_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = acceptances.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            acceptance_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            acceptance_removed += value if type(value) is int else 0
            acceptance_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= acceptance_discovered == 8
        acceptance_failed = max(acceptance_failed, acceptances.failed_count())
        traces = self.workflow.trace_artifacts
        trace_discovered = traces.discover()
        trace_retired = trace_removed = trace_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = traces.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            trace_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            trace_removed += value if type(value) is int else 0
            trace_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= trace_discovered == 8
        trace_failed = max(trace_failed, traces.failed_count())
        segments = self.workflow.segment_artifacts
        segment_discovered = segments.discover()
        segment_retired = segment_removed = segment_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = segments.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            segment_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            segment_removed += value if type(value) is int else 0
            segment_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= segment_discovered == 8
        segment_failed = max(segment_failed, segments.failed_count())
        capsules = self.workflow.trace_capsules
        capsule_discovered = capsules.discover()
        more |= capsules.resume_more
        capsule_retired = capsule_removed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = capsules.run_once()
            if current["state"] in {"idle", "disabled"}:
                break
            value = current.get("retired", 0)
            capsule_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            capsule_removed += value if type(value) is int else 0
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= capsule_discovered == 8
        capsule_failed = capsules.failed_count()
        capsule_stats: dict[str, JsonValue] = (
            {
                "discovered_trace_capsule_weeks": capsule_discovered,
                "retired_named_trace_capsules": capsule_retired,
                "removed_trace_capsule_bytes": capsule_removed,
                "failed_trace_capsule_weeks": capsule_failed,
            }
            if capsules.enabled
            else {}
        )
        if capsules.resumed_count:
            capsule_stats["resumed_trace_capsule_weeks"] = capsules.resumed_count
        empty_positions = self.workflow.empty_positions
        empty_discovered = empty_positions.discover()
        more |= empty_positions.resume_more
        empty_retired = empty_removed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = empty_positions.run_once()
            if current["state"] in {"idle", "disabled"}:
                break
            value = current.get("retired", 0)
            empty_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            empty_removed += value if type(value) is int else 0
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= empty_discovered == 8
        empty_failed = empty_positions.failed_count()
        empty_stats: dict[str, JsonValue] = (
            {
                "discovered_nonresident_position_weeks": empty_discovered,
                "retired_nonresident_positions": empty_retired,
                "removed_nonresident_position_bytes": empty_removed,
                "failed_nonresident_position_weeks": empty_failed,
            }
            if empty_positions.enabled
            else {}
        )
        if empty_positions.resumed_count:
            empty_stats["resumed_nonresident_position_weeks"] = empty_positions.resumed_count
        pipelines = self.workflow.pipeline_batches
        pipeline_discovered = pipelines.discover()
        more |= pipelines.resume_more
        pipeline_retired = pipeline_removed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = pipelines.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            pipeline_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            pipeline_removed += value if type(value) is int else 0
            if current["state"] in {"waiting", "failed"}:
                if isinstance(current.get("reason"), str):
                    waiting.add(str(current["reason"]))
                break
        else:
            more = True
        more |= pipeline_discovered == 8
        pipeline_failed = pipelines.failed_count()
        pipeline_stats: dict[str, JsonValue] = (
            {
                "discovered_pipeline_batch_weeks": pipeline_discovered,
                "retired_pipeline_batch_rows": pipeline_retired,
                "removed_pipeline_batch_bytes": pipeline_removed,
                "failed_pipeline_batch_weeks": pipeline_failed,
            }
            if pipelines.enabled
            else {}
        )
        if pipelines.resumed_count:
            pipeline_stats["resumed_pipeline_batch_weeks"] = pipelines.resumed_count
        derived_logs = self.workflow.derived_logs
        derived_discovered = derived_logs.discover()
        derived_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            derived_current = derived_logs.run_once()
            if derived_current["state"] == "idle":
                break
            value = derived_current.get("rows", 0)
            derived_rows += value if type(value) is int else 0
            if derived_current["state"] in {"waiting", "failed"}:
                reason = derived_current.get("reason")
                if isinstance(reason, str):
                    waiting.add(reason)
                break
        else:
            more = True
        derived_stats: dict[str, JsonValue] = (
            {
                "retired_derivation_progress_rows": derived_rows,
                "discovered_derived_log_scopes": derived_discovered,
                "failed_derived_log_scopes": derived_logs.failed_count(),
            }
            if derived_logs.enabled
            else {}
        )
        enqueued_logs = self.workflow.enqueued_logs
        enqueued_discovered = enqueued_logs.discover()
        enqueued_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            enqueued_current = enqueued_logs.run_once()
            if enqueued_current["state"] == "idle":
                break
            value = enqueued_current.get("rows", 0)
            enqueued_rows += value if type(value) is int else 0
            if enqueued_current["state"] in {"waiting", "failed"}:
                reason = enqueued_current.get("reason")
                if isinstance(reason, str):
                    waiting.add(reason)
                break
        else:
            more = True
        enqueued_stats: dict[str, JsonValue] = (
            {
                "retired_enqueued_progress_rows": enqueued_rows,
                "discovered_enqueued_log_scopes": enqueued_discovered,
                "failed_enqueued_log_scopes": enqueued_logs.failed_count(),
            }
            if enqueued_logs.enabled
            else {}
        )
        closed_layout_logs = self.workflow.closed_layout_logs
        closed_layout_discovered = closed_layout_logs.discover()
        closed_layout_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            closed_layout_current = closed_layout_logs.run_once()
            if closed_layout_current["state"] == "idle":
                break
            value = closed_layout_current.get("rows", 0)
            closed_layout_rows += value if type(value) is int else 0
            if closed_layout_current["state"] in {"waiting", "failed"}:
                reason = closed_layout_current.get("reason")
                if isinstance(reason, str):
                    waiting.add(reason)
                break
        else:
            more = True
        closed_layout_stats: dict[str, JsonValue] = (
            {
                "retired_closed_layout_progress_rows": closed_layout_rows,
                "discovered_closed_layout_log_scopes": closed_layout_discovered,
                "failed_closed_layout_log_scopes": closed_layout_logs.failed_count(),
            }
            if closed_layout_logs.enabled
            else {}
        )
        prepared_logs = self.workflow.prepared_logs
        prepared_discovered = prepared_logs.discover()
        more |= prepared_logs.discovery_more
        if prepared_logs.discovery_attention_reason:
            waiting.add(prepared_logs.discovery_attention_reason)
        prepared_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            prepared_current = prepared_logs.run_once()
            if prepared_current["state"] == "idle":
                break
            value = prepared_current.get("rows", 0)
            prepared_rows += value if type(value) is int else 0
            if prepared_current["state"] in {"waiting", "failed"}:
                reason = prepared_current.get("reason")
                if isinstance(reason, str):
                    waiting.add(reason)
                break
        else:
            more = True
        more |= prepared_logs.discovery_more
        prepared_stats: dict[str, JsonValue] = (
            {
                "retired_prepared_progress_rows": prepared_rows,
                "discovered_prepared_log_scopes": prepared_discovered,
                "failed_prepared_log_scopes": prepared_logs.failed_count(),
                "blocked_prepared_log_work": prepared_logs.discovery_blocked_count,
                "prepared_log_attention_reason": prepared_logs.discovery_attention_reason,
            }
            if prepared_logs.enabled
            else {}
        )
        coverage_logs = self.workflow.coverage_logs
        coverage_discovered = coverage_logs.discover()
        more |= coverage_logs.discovery_more
        coverage_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            coverage_current = coverage_logs.run_once()
            if coverage_current["state"] == "idle":
                break
            value = coverage_current.get("rows", 0)
            coverage_rows += value if type(value) is int else 0
            if coverage_current["state"] in {"waiting", "failed", "blocked"}:
                reason = coverage_current.get("reason")
                if isinstance(reason, str):
                    waiting.add(reason)
                break
        else:
            more = True
        more |= coverage_logs.discovery_more
        coverage_stats: dict[str, JsonValue] = (
            {
                "retired_coverage_progress_rows": coverage_rows,
                "discovered_coverage_log_scopes": coverage_discovered,
                "failed_coverage_log_scopes": coverage_logs.failed_count(),
                "blocked_coverage_log_scopes": coverage_logs.blocked_count(),
                "remaining_coverage_log_proofs": coverage_logs.remaining_count(),
            }
            if coverage_logs.enabled
            else {}
        )
        legacy_windows = self.workflow.legacy_window_details
        coverage_days = self.workflow.coverage_days
        coverage_day_discovered = coverage_days.discover()
        more |= coverage_days.discovery_more
        coverage_day_rows = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            day_current = coverage_days.run_once()
            if day_current["state"] == "idle":
                break
            day_value = day_current.get("retired", 0)
            coverage_day_rows += day_value if type(day_value) is int else 0
            if day_current["state"] in {"blocked", "failed", "lost_work"}:
                day_reason = day_current.get("reason")
                if isinstance(day_reason, str):
                    waiting.add(day_reason)
                break
        else:
            more = True
        if coverage_days.enabled:
            coverage_stats.update(
                {
                    "retired_coverage_day_rows": coverage_day_rows,
                    "discovered_coverage_days": coverage_day_discovered,
                    "failed_coverage_days": coverage_days.failed_count(),
                }
            )
        legacy_window_discovered = legacy_windows.discover()
        legacy_window_retired = legacy_window_removed = legacy_window_failed = 0
        for _ in range(self.max_steps):
            if stopping():
                break
            current = legacy_windows.run_once()
            if current["state"] == "idle":
                break
            value = current.get("retired", 0)
            legacy_window_retired += value if type(value) is int else 0
            value = current.get("removed_bytes", 0)
            legacy_window_removed += value if type(value) is int else 0
            legacy_window_failed += current["state"] in {"failed", "lost_claim"}
            if current["state"] == "waiting" and isinstance(current.get("reason"), str):
                waiting.add(str(current["reason"]))
        else:
            more = True
        more |= legacy_window_discovered == 8
        legacy_window_failed = max(legacy_window_failed, legacy_windows.failed_count())
        deadlines = [
            value
            for value in (
                self.work.next_due_at(),
                self.workflow.handoff_sources.next_due_at(),
                journal.next_due_at(),
                operations.next_due_at(),
                entries.next_due_at(),
                aggregates.next_due_at(),
                closed.next_due_at(),
                progress_logs.next_due_at(),
                derived_logs.next_due_at(),
                enqueued_logs.next_due_at(),
                closed_layout_logs.next_due_at(),
                prepared_logs.next_due_at(),
                coverage_logs.next_due_at(),
                coverage_days.next_due_at(),
                acceptances.next_due_at(),
                traces.next_due_at(),
                segments.next_due_at(),
                capsules.next_due_at(),
                empty_positions.next_due_at(),
                pipelines.next_due_at(),
                legacy_windows.next_due_at(),
            )
            if value is not None
        ]
        due = min(deadlines) if deadlines else None
        if more and (due is None or due > self.clock()):
            due = self.clock()
        return {
            "state": "weekly_retention_processed",
            **operation_stats,
            **closed_stats,
            **progress_stats,
            **derived_stats,
            **enqueued_stats,
            **closed_layout_stats,
            **prepared_stats,
            **coverage_stats,
            **entry_stats,
            **aggregate_stats,
            **capsule_stats,
            **empty_stats,
            **pipeline_stats,
            "discovered": discovered,
            "accounting_source_closure_attention": [
                str(reason) for reason in sorted(self.workflow.handoff_sources.attention.values())
            ],
            "progressed_steps": progressed,
            "completed": completed,
            "failed": failed,
            "retired_payloads": retired,
            "compacted_receipts": compacted,
            "retired_working_proofs": proofs,
            "retired_day_details": details,
            "retired_detail_bytes": detail_bytes,
            "discovered_derivation_weeks": journal_discovered,
            "retired_derivation_artifacts": journal_retired,
            "removed_derivation_bytes": journal_removed,
            "failed_derivation_weeks": journal_failed,
            "discovered_acceptance_weeks": acceptance_discovered,
            "retired_acceptance_artifacts": acceptance_retired,
            "removed_acceptance_bytes": acceptance_removed,
            "failed_acceptance_weeks": acceptance_failed,
            "waiting_reasons": [str(reason) for reason in sorted(waiting)],
            "discovered_trace_weeks": trace_discovered,
            "retired_trace_artifacts": trace_retired,
            "removed_trace_bytes": trace_removed,
            "failed_trace_weeks": trace_failed,
            "discovered_segment_weeks": segment_discovered,
            "retired_segment_artifacts": segment_retired,
            "removed_segment_bytes": segment_removed,
            "failed_segment_weeks": segment_failed,
            "discovered_legacy_window_weeks": legacy_window_discovered,
            "retired_legacy_window_details": legacy_window_retired,
            "removed_legacy_window_bytes": legacy_window_removed,
            "failed_legacy_window_weeks": legacy_window_failed,
            "needs_attention": bool(
                failed
                or self.workflow.handoff_sources.attention
                or journal_failed
                or acceptance_failed
                or trace_failed
                or segment_failed
                or capsule_failed
                or empty_failed
                or pipeline_failed
                or legacy_window_failed
                or operation_failed
                or entry_failed
                or aggregate_failed
                or closed.failed_count()
                or progress_logs.failed_count()
                or derived_logs.failed_count()
                or enqueued_logs.failed_count()
                or closed_layout_logs.failed_count()
                or coverage_logs.failed_count()
                or coverage_logs.blocked_count()
                or prepared_logs.failed_count()
                or prepared_logs.discovery_blocked_count
            ),
            "next_due_at": due.isoformat() if due is not None else None,
        }, due

    def run(
        self, stopping: Callable[[], bool], emit: Callable[[dict[str, JsonValue]], None]
    ) -> None:
        if self.listener is None:
            self._run(stopping, emit)
            return
        shutdown, output = Event(), Lock()

        def report(value: dict[str, JsonValue]) -> None:
            with output:
                emit(value)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.listener.run, lambda: stopping() or shutdown.is_set(), report)
            worker.add_done_callback(lambda _: self.notify())

            def done() -> bool:
                if worker.done():
                    worker.result()
                    return True
                return stopping() or shutdown.is_set()

            try:
                self._run(done, report)
            finally:
                shutdown.set()
                self.notify()
            worker.result()

    def _run(
        self, stopping: Callable[[], bool], emit: Callable[[dict[str, JsonValue]], None]
    ) -> None:
        failures = 0
        signature: object = None
        while not stopping():
            self.wakeup.clear()
            try:
                result, due = self.drain(stopping)
                failures = 0
            except (DomainError, SQLAlchemyError) as error:
                failures += 1
                due = self.clock() + timedelta(seconds=min(900, 60 * 2 ** min(4, failures - 1)))
                result = {
                    "state": "weekly_retention_retry",
                    "needs_attention": True,
                    "error_code": error.code
                    if isinstance(error, DomainError)
                    else "DEPENDENCY_UNAVAILABLE",
                }
            current = (
                result["state"],
                result.get("error_code"),
                result.get("waiting_reasons"),
                result.get("needs_attention"),
            )
            if (
                current != signature
                or result.get("progressed_steps")
                or result.get("discovered")
                or result.get("retired_derivation_artifacts")
                or result.get("discovered_derivation_weeks")
                or result.get("retired_daily_rollup_details")
                or result.get("discovered_daily_aggregate_weeks")
                or result.get("retired_normal_progress_rows")
                or result.get("retired_ledger_entry_rows")
                or result.get("closed_ledger_diagnostics")
                or result.get("discovered_closed_ledger_weeks")
                or result.get("retired_acceptance_artifacts")
                or result.get("discovered_acceptance_weeks")
                or result.get("retired_ledger_operation_bodies")
                or result.get("discovered_ledger_operation_weeks")
                or result.get("retired_ledger_entry_bodies")
                or result.get("discovered_ledger_entry_weeks")
                or result.get("retired_trace_artifacts")
                or result.get("discovered_trace_weeks")
                or result.get("retired_segment_artifacts")
                or result.get("retired_named_trace_capsules")
                or result.get("retired_nonresident_positions")
                or result.get("discovered_nonresident_position_weeks")
                or result.get("retired_pipeline_batch_rows")
                or result.get("discovered_pipeline_batch_weeks")
                or result.get("retired_derivation_progress_rows")
                or result.get("retired_closed_layout_progress_rows")
                or result.get("retired_prepared_progress_rows")
                or result.get("discovered_prepared_log_scopes")
                or result.get("discovered_trace_capsule_weeks")
                or result.get("discovered_segment_weeks")
                or result.get("retired_legacy_window_details")
                or result.get("discovered_legacy_window_weeks")
            ):
                emit(result)
                signature = current
            if stopping():
                break
            self.wakeup.wait(max(0.0, (due - self.clock()).total_seconds()) if due else None)


def automatic_retention_runner(
    config: WeeklyRetentionConfig,
    sessions: sessionmaker[Session],
    *,
    clock: Callable[[], datetime] | None = None,
) -> WeeklyRetentionRunner:
    if not config.enabled:
        raise ValueError("Weekly retention is not enabled")
    clock = clock or (lambda: datetime.now(UTC))
    work = WeekRetentionWorkService(
        sessions,
        tuple(plan.id for plan in config.plans),
        enabled=True,
        lease_seconds=config.lease_seconds,
        retry_seconds=config.retry_seconds,
        clock=clock,
    )
    workflow = WeeklyRetentionWorkflow(
        CoverageScheduleService(sessions, enabled=True, clock=clock),
        work,
        config.plans,
        transaction_timeout_ms=config.transaction_timeout_ms,
        day_details_enabled=config.day_details_enabled,
        keep_complete_detail_weeks=config.keep_complete_detail_weeks,
        derivation_artifacts_enabled=config.derivation_artifacts_enabled,
        acceptance_artifacts_enabled=config.acceptance_artifacts_enabled,
        trace_artifacts_enabled=config.trace_artifacts_enabled,
        segment_artifacts_enabled=config.segment_artifacts_enabled,
        legacy_window_details_enabled=config.legacy_window_details_enabled,
        ledger_operation_artifacts_enabled=config.ledger_operation_artifacts_enabled,
        ledger_entry_artifacts_enabled=config.ledger_entry_artifacts_enabled,
        daily_aggregate_artifacts_enabled=config.daily_aggregate_artifacts_enabled,
        ledger_prefix_rows_enabled=config.ledger_prefix_rows_enabled,
        normal_progress_logs_enabled=config.normal_progress_logs_enabled,
        trace_capsule_details_enabled=config.trace_capsule_details_enabled,
        empty_trace_positions_enabled=config.empty_trace_positions_enabled,
        pipeline_batch_rows_enabled=config.pipeline_batch_rows_enabled,
        prepared_progress_logs_enabled=config.prepared_progress_logs_enabled,
        coverage_progress_logs_enabled=config.coverage_progress_logs_enabled,
        coverage_day_details_enabled=config.coverage_day_details_enabled,
        derivation_progress_logs_enabled=config.derivation_progress_logs_enabled,
        enqueued_progress_logs_enabled=config.enqueued_progress_logs_enabled,
        closed_layout_logs_enabled=config.closed_layout_logs_enabled,
        enqueued_progress_layout_method=config.enqueued_progress_layout_method,
    )
    runner = WeeklyRetentionRunner(workflow, max_steps=config.max_steps_per_tick)
    if sessions.kw["bind"].dialect.name == "postgresql":
        runner.listener = DatabaseWorkListener(
            config.database_url.get_secret_value(),
            RETENTION_WAKE_CHANNEL,
            frozenset(str(plan.id) for plan in config.plans),
            runner.notify,
        )
    return runner


def main(argv: list[str] | None = None) -> int:
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    operation = parser.add_mutually_exclusive_group(required=True)
    for flag in ("validate", "status", "once", "run"):
        operation.add_argument("--" + flag, action="store_true")
    operation.add_argument("--retry-derivation-work", type=UUID)
    operation.add_argument("--retry-acceptance-work", type=UUID)
    operation.add_argument("--retry-ledger-operation-work", type=UUID)
    operation.add_argument("--retry-ledger-entry-work", type=UUID)
    operation.add_argument("--retry-daily-aggregate-work", type=UUID)
    operation.add_argument("--retry-closed-ledger-work", type=UUID)
    operation.add_argument("--retry-trace-work", type=UUID)
    operation.add_argument("--retry-segment-work", type=UUID)
    operation.add_argument("--retry-trace-capsule-work", type=UUID)
    operation.add_argument("--retry-empty-position-work", type=UUID)
    operation.add_argument("--retry-pipeline-batch-work", type=UUID)
    operation.add_argument("--retry-window-detail-work", type=UUID)
    operation.add_argument("--retry-derived-log-scope", type=UUID)
    operation.add_argument("--retry-enqueued-log-scope", type=UUID)
    operation.add_argument("--retry-prepared-log-work", type=UUID)
    operation.add_argument("--retry-closed-layout-log-scope", type=UUID)
    parser.add_argument("--expected-updated-at", type=datetime.fromisoformat)
    parser.add_argument("--expected-scope-fingerprint")
    args = parser.parse_args(argv)
    if bool(
        args.retry_derivation_work
        or args.retry_acceptance_work
        or args.retry_ledger_operation_work
        or args.retry_ledger_entry_work
        or args.retry_daily_aggregate_work
        or args.retry_closed_ledger_work
        or args.retry_trace_work
        or args.retry_segment_work
        or args.retry_trace_capsule_work
        or args.retry_empty_position_work
        or args.retry_pipeline_batch_work
        or args.retry_window_detail_work
    ) != bool(args.expected_updated_at):
        parser.error("Artifact retry requires its exact --expected-updated-at timestamp")
    progress_retry = (
        args.retry_derived_log_scope
        or args.retry_enqueued_log_scope
        or args.retry_prepared_log_work
        or args.retry_closed_layout_log_scope
    )
    if bool(progress_retry) != bool(args.expected_scope_fingerprint):
        parser.error("Progress retry requires its exact --expected-scope-fingerprint")
    engine = None
    stopping = False

    def request_stop(_signal: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    try:
        config = read_private(args.config, WeeklyRetentionConfig)
        if args.validate or not config.enabled:
            print(
                json.dumps(
                    {"state": "valid" if args.validate else "paused", "database_accessed": False}
                )
            )
            return 0
        engine = build_engine(config.database_url.get_secret_value())
        check_database(engine)
        runner = automatic_retention_runner(config, session_factory(engine))
        if progress_retry:
            if args.retry_derived_log_scope:
                scope = runner.workflow.derived_logs.retry_scope(
                    args.retry_derived_log_scope, args.expected_scope_fingerprint
                )
            elif args.retry_enqueued_log_scope:
                scope = runner.workflow.enqueued_logs.retry_scope(
                    args.retry_enqueued_log_scope, args.expected_scope_fingerprint
                )
            elif args.retry_prepared_log_work:
                scope = runner.workflow.prepared_logs.retry_work(
                    args.retry_prepared_log_work, args.expected_scope_fingerprint
                )
            else:
                scope = runner.workflow.closed_layout_logs.retry_scope(
                    args.retry_closed_layout_log_scope, args.expected_scope_fingerprint
                )
            print(json.dumps({"state": "ready", "scope_id": str(scope.id)}))
            return 0
        if args.retry_derivation_work:
            runner.workflow.derivation_artifacts.retry(
                args.retry_derivation_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_derivation_work)}))
            return 0
        if args.retry_acceptance_work:
            runner.workflow.acceptance_artifacts.retry(
                args.retry_acceptance_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_acceptance_work)}))
            return 0
        if args.retry_ledger_operation_work:
            runner.workflow.ledger_operation_artifacts.retry(
                args.retry_ledger_operation_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_ledger_operation_work)}))
            return 0
        if args.retry_ledger_entry_work:
            runner.workflow.ledger_entry_artifacts.retry(
                args.retry_ledger_entry_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_ledger_entry_work)}))
            return 0
        if args.retry_daily_aggregate_work:
            runner.workflow.daily_aggregate_artifacts.retry(
                args.retry_daily_aggregate_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_daily_aggregate_work)}))
            return 0
        if args.retry_closed_ledger_work:
            runner.workflow.closed_ledger.retry(
                args.retry_closed_ledger_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_closed_ledger_work)}))
            return 0
        if args.retry_trace_work:
            runner.workflow.trace_artifacts.retry(args.retry_trace_work, args.expected_updated_at)
            print(json.dumps({"state": "ready", "work_id": str(args.retry_trace_work)}))
            return 0
        if args.retry_segment_work:
            runner.workflow.segment_artifacts.retry(
                args.retry_segment_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_segment_work)}))
            return 0
        if args.retry_pipeline_batch_work:
            runner.workflow.pipeline_batches.retry(
                args.retry_pipeline_batch_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_pipeline_batch_work)}))
            return 0
        if args.retry_window_detail_work:
            runner.workflow.legacy_window_details.retry(
                args.retry_window_detail_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_window_detail_work)}))
            return 0
        if args.retry_trace_capsule_work:
            runner.workflow.trace_capsules.retry(
                args.retry_trace_capsule_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_trace_capsule_work)}))
            return 0
        if args.retry_empty_position_work:
            runner.workflow.empty_positions.retry(
                args.retry_empty_position_work, args.expected_updated_at
            )
            print(json.dumps({"state": "ready", "work_id": str(args.retry_empty_position_work)}))
            return 0
        if args.status:
            operation_status = runner.workflow.ledger_operation_artifacts
            entry_status = runner.workflow.ledger_entry_artifacts
            aggregate_status = runner.workflow.daily_aggregate_artifacts
            deadlines = [
                value
                for value in (
                    runner.work.next_due_at(),
                    runner.workflow.derivation_artifacts.next_due_at(),
                    runner.workflow.ledger_operation_artifacts.next_due_at(),
                    runner.workflow.ledger_entry_artifacts.next_due_at(),
                    aggregate_status.next_due_at(),
                    runner.workflow.closed_ledger.next_due_at(),
                    runner.workflow.progress_logs.next_due_at(),
                    runner.workflow.derived_logs.next_due_at(),
                    runner.workflow.enqueued_logs.next_due_at(),
                    runner.workflow.closed_layout_logs.next_due_at(),
                    runner.workflow.prepared_logs.next_due_at(),
                    runner.workflow.coverage_logs.next_due_at(),
                    runner.workflow.coverage_days.next_due_at(),
                    runner.workflow.acceptance_artifacts.next_due_at(),
                    runner.workflow.trace_artifacts.next_due_at(),
                    runner.workflow.segment_artifacts.next_due_at(),
                    runner.workflow.trace_capsules.next_due_at(),
                    runner.workflow.empty_positions.next_due_at(),
                    runner.workflow.pipeline_batches.next_due_at(),
                    runner.workflow.legacy_window_details.next_due_at(),
                )
                if value is not None
            ]
            due = min(deadlines) if deadlines else None
            print(
                json.dumps(
                    {
                        "state": "status",
                        "next_due_at": due.isoformat() if due else None,
                        "derivation_artifacts": runner.workflow.derivation_artifacts.recent(),
                        **(
                            {"ledger_operation_artifacts": operation_status.recent()}
                            if operation_status.enabled
                            else {}
                        ),
                        **(
                            {"ledger_entry_artifacts": entry_status.recent()}
                            if entry_status.enabled
                            else {}
                        ),
                        "acceptance_artifacts": runner.workflow.acceptance_artifacts.recent(),
                        **(
                            {"daily_aggregate_artifacts": aggregate_status.recent()}
                            if aggregate_status.enabled
                            else {}
                        ),
                        **(
                            {"closed_ledger_rows": runner.workflow.closed_ledger.recent()}
                            if runner.workflow.closed_ledger.enabled
                            else {}
                        ),
                        "trace_artifacts": runner.workflow.trace_artifacts.recent(),
                        "segment_artifacts": runner.workflow.segment_artifacts.recent(),
                        "trace_capsules": runner.workflow.trace_capsules.recent(),
                        **(
                            {"nonresident_positions": runner.workflow.empty_positions.recent()}
                            if runner.workflow.empty_positions.enabled
                            else {}
                        ),
                        **(
                            {"pipeline_batches": runner.workflow.pipeline_batches.recent()}
                            if runner.workflow.pipeline_batches.enabled
                            else {}
                        ),
                        "legacy_window_details": runner.workflow.legacy_window_details.recent(),
                        "registered_through": {
                            str(plan.id): (
                                week.isoformat()
                                if (week := runner.work.latest_week(plan.id))
                                else None
                            )
                            for plan in config.plans
                        },
                    }
                )
            )
            return 0
        if args.once:
            result, _ = runner.drain()
            print(json.dumps(result))
            return int(bool(result["needs_attention"]))
        for value in (signal.SIGINT, signal.SIGTERM):
            signal.signal(value, request_stop)
        # The callback remains lock-free; short waits only supervise stop flags.
        import threading

        def wake_on_stop() -> None:
            while not stopping:
                stop_wait.wait(0.1)
            runner.notify()

        stop_wait = Event()
        watcher = threading.Thread(target=wake_on_stop, daemon=True)
        watcher.start()
        try:
            runner.run(lambda: stopping, lambda result: print(json.dumps(result), flush=True))
        finally:
            stopping = True
            stop_wait.set()
            runner.notify()
            watcher.join(timeout=1)
        return 0
    except (ValueError, OSError, DomainError, SQLAlchemyError) as error:
        print(
            json.dumps(
                {
                    "state": "failed",
                    "error_code": error.code
                    if isinstance(error, DomainError)
                    else "DEPENDENCY_UNAVAILABLE",
                }
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
