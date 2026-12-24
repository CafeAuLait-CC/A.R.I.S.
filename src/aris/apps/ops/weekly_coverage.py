"""Manual opt-in calendar coverage coordinator; never installs a recurring service."""

import argparse
import json
import os
import signal
import sys
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Condition, Event, Lock
from time import monotonic, sleep
from uuid import UUID, uuid4

from pydantic import Field, JsonValue, SecretStr, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from aris.apps.composition.daily_coverage import (
    daily_coverage_step,
    prepare_day_revision,
    verify_daily_coverage,
    verify_day_revision,
)
from aris.apps.composition.lyra_coverage import (
    CoverageBuildTarget,
    LyraCoverageRuntimeConfig,
    build_lyra_coverage_components,
)
from aris.apps.composition.report_corrections import ReportCorrectionCoordinator
from aris.apps.composition.verified_week_retention import (
    RetireVerifiedWeek,
    prepare_verified_week_batch,
    retire_verified_week_batch,
)
from aris.apps.composition.weekly_retention import preview_week_retention
from aris.apps.ops.identity import read_private
from aris.apps.ops.service_group import ServiceContext
from aris.apps.ops.weekly_digest import WeeklyDigestConfig, WeeklyDigestRunner, automatic_runner
from aris.apps.ops.weekly_retention import (
    WeeklyRetentionConfig,
    WeeklyRetentionRunner,
    automatic_retention_runner,
)
from aris.apps.worker.current_coverage import (
    CurrentCoverageRunner,
    automatic_current_coverage_runner,
)
from aris.apps.worker.report_corrections import ReportCorrectionRunner
from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.core.scheduler.schemas import SchedulerContext
from aris.interfaces.slack.weekly_digest import combined_week_slack_preview
from aris.interfaces.usage.combined_week_export import combined_week_csv, combined_week_html
from aris.modules.lyra.coverage_fragment_service import FragmentLedgerBusy
from aris.modules.lyra.current_coverage_service import CurrentCoverageRuntimeConfig
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.coverage_schedule_service import CoverageScheduleService
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.nova.report_correction_sources import ReportCorrectionSources
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.weekly_coverage import weekly_coverage_target
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext

MAX_PLAN_FAILURES = 3
MAX_LEDGER_YIELDS = 2


class WeeklyCoverageConfig(AccessContract):
    enabled: bool = Field(default=False, strict=True)
    environment: str = Field(default="development", pattern=r"^(development|test)$")
    database_url: SecretStr = Field(min_length=1, repr=False)
    plans: tuple[CoverageScheduleDefinition, ...] = Field(default=(), max_length=8)
    poll_seconds: int = Field(default=5, ge=1, le=60, strict=True)
    prefix_proofs_per_tick: int = Field(default=1, ge=1, le=8, strict=True)
    transaction_timeout_ms: int = Field(default=300000, ge=1000, le=300000, strict=True)
    weekly_digest_config: Path | None = None
    weekly_retention_config: Path | None = None
    report_correction_namespace: IdentityNamespace | None = None
    report_correction_plans: tuple[CoverageScheduleDefinition, ...] = Field(
        default=(), max_length=8
    )

    @model_validator(mode="after")
    def explicit_target(self) -> "WeeklyCoverageConfig":
        try:
            url = make_url(self.database_url.get_secret_value())
        except ArgumentError:
            raise ValueError("weekly coverage database URL is invalid") from None
        if (
            url.drivername not in {"postgresql+psycopg", "sqlite+pysqlite"}
            or not url.database
            or url.database == ":memory:"
        ):
            raise ValueError("weekly coverage requires an existing persistent database")
        if (self.enabled and not self.plans) or len({plan.id for plan in self.plans}) != len(
            self.plans
        ):
            raise ValueError("weekly coverage requires explicit unique plans")
        if self.report_correction_namespace is not None and (
            url.drivername != "postgresql+psycopg"
            or not self.enabled
            or not self.report_correction_plans
        ):
            raise ValueError(
                "Report correction wakeups require an enabled PostgreSQL daily calendar"
            )
        sources = {
            (plan.configuration.trace.agent_id, plan.calendar.scope.id)
            for plan in self.plans
            if plan.daily_rollups
        }
        if (
            bool(self.report_correction_plans) != (self.report_correction_namespace is not None)
            or len({plan.id for plan in self.report_correction_plans})
            != len(self.report_correction_plans)
            or any(
                not plan.daily_rollups
                or (plan.configuration.trace.agent_id, plan.calendar.scope.id) not in sources
                for plan in self.report_correction_plans
            )
        ):
            raise ValueError(
                "Correction calendars require explicit unique current or historical node sources"
            )
        return self


def run_tick(
    config: WeeklyCoverageConfig,
    schedules: CoverageScheduleService,
    *,
    status_only: bool = False,
    clock: Callable[[], datetime] | None = None,
    from_daily_week: date | None = None,
    wait_for_stream: bool = False,
) -> dict[str, JsonValue]:
    if not config.enabled and not status_only:
        return {
            "state": "paused",
            "current_quota_authorization": False,
            "plans": [],
            "made_progress": False,
        }
    now = (clock or schedules.clock)()
    context = SchedulerContext(request_id="weekly-coverage-" + str(uuid4()))
    items: list[JsonValue] = []
    attention = False
    for definition in config.plans:
        try:
            if from_daily_week is not None:
                items.append(
                    daily_coverage_step(
                        schedules.sessions,
                        definition,
                        from_daily_week,
                        clock=clock or (lambda: datetime.now(UTC)),
                        status_only=status_only,
                        prefix_proofs_per_tick=config.prefix_proofs_per_tick,
                        transaction_timeout_ms=config.transaction_timeout_ms,
                    )
                )
                continue
            progress = schedules.select(context, definition, status_only=status_only)
            if progress is None:
                items.append({"schedule_id": str(definition.id), "state": "not_registered"})
                continue
            period = weekly_report_period(definition.calendar, progress.next_week)
            if definition.daily_rollups:
                step = daily_coverage_step(
                    schedules.sessions,
                    definition,
                    period.week,
                    clock=clock or schedules.clock,
                    status_only=status_only,
                    prefix_proofs_per_tick=config.prefix_proofs_per_tick,
                    transaction_timeout_ms=config.transaction_timeout_ms,
                    include_weekly=False,
                    wait_for_stream=wait_for_stream,
                )
                if step["state"] == "report_ready" and not status_only:
                    saved_daily = schedules.complete_daily(context, definition, period.week)
                    step.update(
                        state="daily_report_saved", result=saved_daily.model_dump(mode="json")
                    )
                items.append(step)
                continue
            if status_only or period.scheduled_for > now:
                items.append(
                    {
                        "schedule_id": str(definition.id),
                        "state": "pending" if period.scheduled_for <= now else "caught_up",
                        "progress": progress.model_dump(mode="json"),
                        "next_due_at": period.scheduled_for.isoformat(),
                    }
                )
                continue
            target = weekly_coverage_target(
                definition.calendar, period, definition.configuration, now=now
            )
            graph = build_lyra_coverage_components(
                schedules.sessions,
                LyraCoverageRuntimeConfig(
                    enabled=True,
                    configuration=definition.configuration,
                    target=CoverageBuildTarget(id=target.id, query=target.query),
                    prepare_prefix=True,
                    prefix_proofs_per_tick=config.prefix_proofs_per_tick,
                    transaction_timeout_ms=config.transaction_timeout_ms,
                ),
                clock=clock,
            )
            # Every finite phase owns its transaction. No coordinator lock spans it.
            step = graph.run_once()
            schedules.select(context, definition, status_only=True)
            if step["state"] == "finished":
                assert graph.service is not None
                saved = schedules.complete(context, definition, period.week, graph.service)
                items.append(
                    {
                        "schedule_id": str(definition.id),
                        "state": "snapshot_saved",
                        "result": saved.model_dump(mode="json"),
                    }
                )
            else:
                items.append(
                    {"schedule_id": str(definition.id), "state": step["state"], "build": step}
                )
        except DomainError as error:
            waiting = error.code in {"COVERAGE_SOURCE_NOT_CAUGHT_UP", "COVERAGE_BUILD_PENDING"}
            attention |= not waiting
            items.append(
                {
                    "schedule_id": str(definition.id),
                    "state": "waiting" if waiting else "failed",
                    "error_code": error.code,
                    **(
                        {"retry_reason": "FRAGMENT_LEDGER_BUSY"}
                        if isinstance(error, FragmentLedgerBusy)
                        else {}
                    ),
                }
            )
    return {
        "state": "read_only" if status_only else "tick_processed",
        "plans": items,
        "needs_attention": attention,
        "made_progress": any(
            isinstance(item, dict)
            and item.get("state")
            in {
                "prefix_prepared",
                "admitted",
                "source_built",
                "snapshot_saved",
                "day_saved",
                "daily_report_saved",
            }
            for item in items
        ),
        "current_quota_authorization": False,
        "notification_delivery": False,
        "autostart_added": False,
    }


def _periodic_wait_seconds(
    result: dict[str, JsonValue],
    clock: Callable[[], datetime],
    retry_seconds: int,
    *,
    source_driven: bool = False,
) -> float:
    plans = result.get("plans")
    if result.get("needs_attention") or not isinstance(plans, list) or not plans:
        return retry_seconds
    plan = plans[0]
    if not isinstance(plan, dict):
        return retry_seconds
    match plan.get("state"):
        case "waiting_ledger":
            return min(5, retry_seconds)
        case "waiting" if plan.get("error_code") == "COVERAGE_SOURCE_NOT_CAUGHT_UP":
            if source_driven:
                # The matching producer wakes this active report when its source
                # advances. Keep only the existing bounded retry as a backstop.
                return retry_seconds
            # A committed source can be caught up for only a few seconds before
            # the next report arrives. Retry this active admission promptly;
            # future days still sleep directly until their calendar deadline.
            return min(1.0, retry_seconds)
        case "future_day":
            due_at = plan.get("due_at")
        case "caught_up":
            due_at = plan.get("next_due_at")
        case "waiting_source":
            due_at = plan.get("retry_at")
        case _:
            return retry_seconds
    if not isinstance(due_at, str):
        return retry_seconds
    remaining = max(0.0, (datetime.fromisoformat(due_at) - clock()).total_seconds())
    return min(retry_seconds, remaining) if plan.get("state") == "waiting_source" else remaining


def run_periodic(
    config: WeeklyCoverageConfig,
    schedules: CoverageScheduleService,
    stop_requested: Callable[[], bool],
    emit: Callable[[dict[str, JsonValue]], None],
    digests: WeeklyDigestRunner | None = None,
    retentions: WeeklyRetentionRunner | None = None,
    current_coverage: CurrentCoverageRunner | None = None,
    corrections: ReportCorrectionRunner | None = None,
    consolidation_sources: frozenset[tuple[str, str]] = frozenset(),
) -> int:
    shutdown = Event()
    output_lock = Lock()
    source_condition = Condition()
    source_versions: dict[str, int] = {}

    def stopping() -> bool:
        return stop_requested() or shutdown.is_set()

    def emit_side_effect(result: dict[str, JsonValue]) -> None:
        if result.get("state") == "current_coverage_processed":
            plans = result.get("plans")
            if isinstance(plans, list):
                with source_condition:
                    changed = False
                    for plan in plans:
                        if (
                            isinstance(plan, dict)
                            and plan.get("state") in ("advanced", "window_reached")
                            and isinstance(node := plan.get("node_id"), str)
                        ):
                            source_versions[node] = source_versions.get(node, 0) + 1
                            changed = True
                    if changed:
                        source_condition.notify_all()
        with output_lock:
            emit(result)

    def run_plan(definition: CoverageScheduleDefinition) -> bool:
        plan_config = config.model_copy(update={"plans": (definition,)})
        uses_stream = (
            current_coverage is not None
            and (
                definition.configuration.fingerprint,
                definition.calendar.timezone,
            )
            in consolidation_sources
        )
        failures = 0
        ledger_yields = 0
        while not stopping():
            with source_condition:
                source_version = source_versions.get(definition.calendar.scope.id, 0)
            tick_started_at = datetime.now(UTC)
            tick_started = monotonic()
            result = (
                run_tick(plan_config, schedules, wait_for_stream=True)
                if uses_stream
                else run_tick(plan_config, schedules)
            )
            result["tick_started_at"] = tick_started_at.isoformat()
            result["tick_elapsed_ms"] = max(0, round((monotonic() - tick_started) * 1000))
            plans = result.get("plans")
            plan = plans[0] if isinstance(plans, list) and len(plans) == 1 else None
            # A short contention burst must not use up all ordinary error retries.
            # Never clear a real failure on a yield. Only a completed check resets it.
            if (
                uses_stream
                and isinstance(plan, dict)
                and plan.get("state") == "failed"
                and plan.get("retry_reason") == "FRAGMENT_LEDGER_BUSY"
                and ledger_yields < MAX_LEDGER_YIELDS
            ):
                ledger_yields += 1
                plan["state"] = "waiting_ledger"
                plan["yield_attempt"] = ledger_yields
                result["needs_attention"] = False
            elif result.get("needs_attention"):
                failures += 1
            else:
                failures = ledger_yields = 0
            with output_lock:
                emit(result)
                if failures >= MAX_PLAN_FAILURES:
                    emit(
                        {
                            "state": "plan_retry_paused",
                            "schedule_id": str(definition.id),
                            "node_id": definition.calendar.scope.id,
                            "consecutive_failures": failures,
                        }
                    )
            if (
                (digests is not None or retentions is not None)
                and isinstance(plans, list)
                and any(
                    isinstance(item, dict) and item.get("state") == "daily_report_saved"
                    for item in plans
                )
            ):
                if digests is not None:
                    digests.notify()
                if retentions is not None:
                    retentions.notify()
            if failures >= MAX_PLAN_FAILURES:
                return True
            if result.get("made_progress") and not failures:
                continue
            waiting_for_source = (
                uses_stream
                and isinstance(plans, list)
                and any(
                    isinstance(item, dict)
                    and (
                        item.get("state") == "waiting_source"
                        or (
                            item.get("state") == "waiting"
                            and item.get("error_code") == "COVERAGE_SOURCE_NOT_CAUGHT_UP"
                        )
                    )
                    for item in plans
                )
            )

            def source_changed(
                waiting: bool = waiting_for_source, version: int = source_version
            ) -> bool:
                return shutdown.is_set() or (
                    waiting and source_versions.get(definition.calendar.scope.id, 0) != version
                )

            with source_condition:
                source_condition.wait_for(
                    source_changed,
                    timeout=_periodic_wait_seconds(
                        result,
                        schedules.clock,
                        config.poll_seconds,
                        source_driven=uses_stream,
                    ),
                )
        return bool(failures)

    needs_attention = False
    with ThreadPoolExecutor(
        max_workers=len(config.plans)
        + (digests is not None)
        + (retentions is not None)
        + (current_coverage is not None)
        + (corrections is not None)
    ) as pool:
        workers = [pool.submit(run_plan, plan) for plan in config.plans]
        digest_worker = (
            pool.submit(digests.run, stopping, emit_side_effect) if digests is not None else None
        )
        retention_worker = (
            pool.submit(retentions.run, stopping, emit_side_effect)
            if retentions is not None
            else None
        )
        coverage_worker = (
            pool.submit(current_coverage.run, stopping, emit_side_effect)
            if current_coverage is not None
            else None
        )
        correction_worker = (
            pool.submit(corrections.run, stopping, emit_side_effect) if corrections else None
        )
        pending = set(workers)
        try:
            while pending and not stop_requested():
                for companion in (
                    digest_worker,
                    retention_worker,
                    coverage_worker,
                    correction_worker,
                ):
                    if companion is not None and companion.done():
                        # A failed companion must not remain unnoticed while
                        # the report threads sleep until the next calendar day.
                        companion.result()
                # The signal handler only sets a flag. Wake waiting plans from normal code.
                completed, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for worker in completed:
                    needs_attention |= worker.result()
        finally:
            shutdown.set()
            with source_condition:
                source_condition.notify_all()
            if digests is not None:
                digests.notify()
            if retentions is not None:
                retentions.notify()
            if current_coverage is not None:
                current_coverage.notify()
            if corrections is not None:
                corrections.notify()
        if digest_worker is not None:
            digest_worker.result()
        if retention_worker is not None:
            retention_worker.result()
        if coverage_worker is not None:
            coverage_worker.result()
        if correction_worker is not None:
            correction_worker.result()
    for worker in pending:
        needs_attention |= worker.result()
    return int(needs_attention)


def main(argv: list[str] | None = None, *, context: ServiceContext | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--current-coverage-config",
        type=Path,
        help="Explicit source-driven current-day companion configuration",
    )
    parser.add_argument(
        "--from-daily-week",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Prepare each local day of one explicit Monday week and preview its report",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    for flag in ("validate", "status", "once", "run"):
        mode.add_argument("--" + flag, action="store_true")
    mode.add_argument(
        "--verify-day",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Recheck a published report day against its retained original evidence",
    )
    mode.add_argument(
        "--review-week",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Show the saved evidence checks of one Monday week",
    )
    mode.add_argument(
        "--retention-week",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Inspect retention dependencies for one Monday week without changing records",
    )
    mode.add_argument(
        "--prepare-retirement",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Save the next exact eligible payload batch without changing the database",
    )
    parser.add_argument("--retirement-node", help="Explicit node for batch preparation")
    parser.add_argument(
        "--retirement-output", type=Path, help="New private batch file; never overwritten"
    )
    mode.add_argument(
        "--retire-batch",
        type=Path,
        metavar="PRIVATE_REVIEWED_BATCH",
        help="Retire one exact batch from a published, fully checked closed week",
    )
    mode.add_argument(
        "--combine-week",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Combine saved node reports for one Monday week",
    )
    mode.add_argument(
        "--day-timeline",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Read consolidated intervals for a day referenced by a saved weekly report",
    )
    mode.add_argument(
        "--prepare-day-revision",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Build or review an unpublished replacement for one saved reporting day",
    )
    mode.add_argument(
        "--verify-day-revision",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Recheck the retained evidence for a prepared replacement day",
    )
    mode.add_argument(
        "--read-day-revision",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Read an exact previously checked draft revision",
    )
    parser.add_argument("--revision-node", help="Select the node whose reporting day is revised")
    parser.add_argument("--revision-id", type=UUID, help="Use the same ID when resuming a revision")
    parser.add_argument(
        "--expected-revision-fingerprint",
        help="Require the exact prepared weekly report in --verify-day-revision",
    )
    parser.add_argument(
        "--format",
        choices=("json", "html", "csv", "slack-preview"),
        help="Output format for --combine-week (default: json)",
    )
    parser.add_argument(
        "--expected-combined-fingerprint",
        help="Require an exact previously viewed combined report",
    )
    parser.add_argument(
        "--record-verification",
        action="store_true",
        help="Save the successful check of --verify-day",
    )
    parser.add_argument(
        "--record-revision-verification",
        action="store_true",
        help="Save the checked draft without publishing it",
    )
    args = parser.parse_args(argv)
    if args.current_coverage_config is not None and not (args.run or args.validate):
        parser.error("Current-day companion requires --run or --validate")
    revision_day = args.prepare_day_revision or args.verify_day_revision or args.read_day_revision
    review = any(
        value is not None
        for value in (
            args.verify_day,
            args.review_week,
            args.retention_week,
            args.retire_batch,
            args.prepare_retirement,
            args.combine_week,
            args.day_timeline,
            revision_day,
        )
    )
    if review and args.from_daily_week is not None:
        parser.error("Choose one operation on a saved natural week")
    if args.prepare_retirement is not None:
        if args.retirement_node is None or args.retirement_output is None:
            parser.error("Batch preparation requires --retirement-node and --retirement-output")
    elif args.retirement_node is not None or args.retirement_output is not None:
        parser.error("Retirement node and output require --prepare-retirement")
    if args.record_verification and args.verify_day is None:
        parser.error("--record-verification requires --verify-day")
    if args.record_revision_verification and args.verify_day_revision is None:
        parser.error("--record-revision-verification requires --verify-day-revision")
    if revision_day is not None and (args.revision_id is None or args.revision_node is None):
        parser.error("Day revision requires --revision-node and --revision-id")
    if revision_day is None and (args.revision_id is not None or args.revision_node is not None):
        parser.error("--revision-id and --revision-node require a day revision operation")
    if (args.verify_day_revision is None) != (args.expected_revision_fingerprint is None):
        parser.error("--verify-day-revision requires --expected-revision-fingerprint")
    if args.combine_week is None and (
        args.format is not None or args.expected_combined_fingerprint is not None
    ):
        parser.error("--format and --expected-combined-fingerprint require --combine-week")
    engine = None
    stop_requested = False

    def request_stop(_signal: int, _frame: object) -> None:
        nonlocal stop_requested
        # Signal callbacks may reenter: do not acquire a threading primitive here.
        stop_requested = True

    try:
        config = read_private(args.config, WeeklyCoverageConfig)
        current_config = (
            read_private(args.current_coverage_config, CurrentCoverageRuntimeConfig)
            if args.current_coverage_config is not None
            else None
        )
        if current_config is not None and any(
            not any(
                node == plan.configuration and current_config.timezone == plan.calendar.timezone
                for plan in config.plans
            )
            for node in current_config.nodes
        ):
            raise ValueError("Current-day coverage differs from the reporting source scope")
        if (
            current_config is not None
            and current_config.enabled
            and (not config.enabled or not all(plan.daily_rollups for plan in config.plans))
        ):
            raise ValueError("Current-day coverage requires the active daily calendar coordinator")
        retention_config = None
        if config.weekly_retention_config is not None:
            retention_config = read_private(config.weekly_retention_config, WeeklyRetentionConfig)

            def retention_scope(plan: CoverageScheduleDefinition) -> tuple[object, ...]:
                return (
                    plan.configuration.fingerprint,
                    plan.calendar.timezone,
                    plan.calendar.owner_id,
                    plan.calendar.scope.type,
                    plan.calendar.scope.id,
                    plan.session_occupancy,
                )

            if retention_config.database_url != config.database_url or not {
                retention_scope(plan) for plan in retention_config.plans
            }.issubset(
                {retention_scope(plan) for plan in (*config.plans, *config.report_correction_plans)}
            ):
                raise ValueError("Weekly retention differs from the reporting source scope")
        if args.from_daily_week is not None:
            for plan in config.plans:
                daily_coverage_targets(plan, args.from_daily_week)
        if review and (not config.plans or any(not plan.daily_rollups for plan in config.plans)):
            raise ValueError("Verification requires configured daily coverage plans")
        if (args.record_verification or args.record_revision_verification) and not config.enabled:
            raise DomainError(
                "WEEKLY_COVERAGE_NOT_CONFIGURED", "Saving coverage evidence is paused", 503
            )
        if args.validate or (not config.enabled and not args.status and not review):
            print(
                json.dumps(
                    {
                        "state": "valid" if args.validate else "paused",
                        "database_accessed": False,
                        "current_quota_authorization": False,
                    }
                )
            )
            return 0
        url = make_url(config.database_url.get_secret_value())
        if url.get_backend_name() == "sqlite" and not Path(url.database or "").is_file():
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Existing migrated database is required", 503
            )
        engine = build_engine(config.database_url.get_secret_value())
        check_database(engine)
        schedules = CoverageScheduleService(session_factory(engine), enabled=config.enabled)
        if args.prepare_retirement is not None:
            selected = tuple(
                plan for plan in config.plans if plan.calendar.scope.id == args.retirement_node
            )
            if len(selected) != 1:
                raise ValueError(
                    "Batch preparation requires one configured plan for the selected node"
                )
            request = prepare_verified_week_batch(schedules, selected[0], args.prepare_retirement)
            body = request.model_dump_json() + "\n"
            if len(body.encode("utf-8")) > 65536:
                raise ValueError("Prepared batch exceeds the private operator document budget")
            assert args.retirement_output is not None
            descriptor = os.open(
                args.retirement_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(descriptor, "w") as document:
                document.write(body)
            print(
                json.dumps(
                    {
                        "state": "prepared",
                        "id": str(request.batch.id),
                        "node_id": request.batch.source.node_id,
                        "first_seq": request.batch.reports[0].seq,
                        "through_seq": request.batch.reports[-1].seq,
                        "payloads": len(request.batch.reports),
                        "database_changed": False,
                        "deletion_enabled": False,
                    }
                )
            )
            return 0
        if args.retire_batch is not None:
            request = read_private(args.retire_batch, RetireVerifiedWeek)
            selected = tuple(
                plan
                for plan in config.plans
                if (plan.configuration.trace.agent_id, plan.configuration.trace.node_id)
                == (request.batch.source.agent_id, request.batch.source.node_id)
            )
            if len(selected) != 1:
                raise ValueError("Retirement requires one configured plan for the exact source")
            receipt = retire_verified_week_batch(
                schedules,
                selected[0],
                PayloadRetirementContext(request_id="weekly-retirement-" + str(request.batch.id)),
                request,
            )
            print(json.dumps(receipt.model_dump(mode="json")))
            return 0
        if revision_day is not None:
            selected = tuple(
                plan for plan in config.plans if plan.calendar.scope.id == args.revision_node
            )
            if len(selected) != 1:
                raise ValueError("Day revision requires one configured plan for the selected node")
            if args.read_day_revision is not None:
                revision = schedules.read_verified_revision(
                    selected[0], revision_day, args.revision_id
                ).model_dump(mode="json")
            elif args.verify_day_revision is not None:
                revision = verify_day_revision(
                    schedules,
                    selected[0],
                    revision_day,
                    args.revision_id,
                    expected_fingerprint=args.expected_revision_fingerprint,
                    transaction_timeout_ms=config.transaction_timeout_ms,
                    record=args.record_revision_verification,
                )
            else:
                revision = prepare_day_revision(
                    schedules,
                    selected[0],
                    revision_day,
                    args.revision_id,
                    prefix_proofs_per_tick=config.prefix_proofs_per_tick,
                    transaction_timeout_ms=config.transaction_timeout_ms,
                )
            print(json.dumps(revision))
            return 0
        if args.retention_week is not None:
            print(
                json.dumps(
                    {
                        "state": "retention_preview",
                        "plans": [
                            preview_week_retention(schedules, plan, args.retention_week).model_dump(
                                mode="json"
                            )
                            for plan in config.plans
                        ],
                        "deletion_enabled": False,
                    }
                )
            )
            return 0
        if args.day_timeline is not None:
            timelines = [
                schedules.saved_day_timeline(plan, args.day_timeline).model_dump(mode="json")
                for plan in config.plans
            ]
            print(json.dumps({"state": "saved_day_timelines", "plans": timelines}))
            return 0
        if args.combine_week is not None:
            report = schedules.combined_week(config.plans, args.combine_week)
            if (
                args.expected_combined_fingerprint is not None
                and args.expected_combined_fingerprint != report.fingerprint
            ):
                raise DomainError("CONFLICT", "Combined weekly report has changed", 409)
            if args.format == "html":
                print(combined_week_html(report))
            elif args.format == "csv":
                print(combined_week_csv(report), end="")
            elif args.format == "slack-preview":
                print(json.dumps(combined_week_slack_preview(report)))
            else:
                print(json.dumps(report.model_dump(mode="json")))
            return 0
        if args.verify_day is not None:
            print(
                json.dumps(
                    {
                        "state": "verified",
                        "plans": [
                            verify_daily_coverage(
                                schedules,
                                plan,
                                args.verify_day,
                                transaction_timeout_ms=config.transaction_timeout_ms,
                                record=args.record_verification,
                            )
                            for plan in config.plans
                        ],
                        "deletion_enabled": False,
                    }
                )
            )
            return 0
        if args.review_week is not None:
            print(
                json.dumps(
                    {
                        "state": "evidence_review",
                        "plans": [
                            {
                                "schedule_id": str(plan.id),
                                **schedules.evidence_review(plan, args.review_week).model_dump(
                                    mode="json"
                                ),
                            }
                            for plan in config.plans
                        ],
                        "deletion_enabled": False,
                    }
                )
            )
            return 0
        if args.run:
            if context is None:
                for value in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(value, request_stop)
            elif args.from_daily_week is not None:
                raise ValueError("Grouped reporting requires the recurring schedule")
            if args.from_daily_week is None:
                digests = None
                retentions = (
                    automatic_retention_runner(retention_config, schedules.sessions)
                    if retention_config is not None and retention_config.enabled
                    else None
                )
                if config.weekly_digest_config is not None:
                    delivery = read_private(config.weekly_digest_config, WeeklyDigestConfig)
                    if (
                        delivery.database_url != config.database_url
                        or set(delivery.plan_ids) != {plan.id for plan in config.plans}
                        or set(delivery.node_ids)
                        != {plan.calendar.scope.id for plan in config.plans}
                    ):
                        raise ValueError("weekly delivery differs from the reporting scope")
                    digests = automatic_runner(delivery, schedules.sessions)
                if context:
                    context.ready.set()
                return run_periodic(
                    config,
                    schedules,
                    context.stop.is_set if context else lambda: stop_requested,
                    lambda result: print(json.dumps(result), flush=True),
                    digests,
                    retentions,
                    automatic_current_coverage_runner(
                        current_config, schedules.sessions, config.database_url.get_secret_value()
                    )
                    if current_config is not None and current_config.enabled
                    else None,
                    ReportCorrectionRunner(
                        ReportCorrectionCoordinator(
                            ReportCorrectionWorkService(
                                ReportCorrectionSources(
                                    schedules.sessions,
                                    config.report_correction_namespace,
                                    config.report_correction_plans,
                                    clock=schedules.clock,
                                ),
                                enabled=True,
                            ),
                            prefix_proofs_per_tick=config.prefix_proofs_per_tick,
                        ),
                        config.database_url.get_secret_value(),
                    )
                    if config.report_correction_namespace is not None
                    else None,
                    frozenset(
                        (node.fingerprint, current_config.timezone) for node in current_config.nodes
                    )
                    if current_config is not None and current_config.enabled
                    else frozenset(),
                )
        while True:
            result = run_tick(
                config, schedules, status_only=args.status, from_daily_week=args.from_daily_week
            )
            print(json.dumps(result), flush=True)
            if args.once or args.status:
                return 1 if result.get("needs_attention") else 0
            if args.from_daily_week is not None:
                plans = result["plans"]
                if (
                    isinstance(plans, list)
                    and plans
                    and all(
                        isinstance(plan, dict) and plan.get("state") == "report_ready"
                        for plan in plans
                    )
                ):
                    return 0
            delay = (
                config.poll_seconds
                if result.get("needs_attention") or not result.get("made_progress")
                else 0
            )
            resume_at = monotonic() + delay
            while not stop_requested:
                remaining = resume_at - monotonic()
                if remaining <= 0:
                    break
                # Keep the configured database poll interval; this wait does no I/O.
                sleep(min(0.1, remaining))
            if stop_requested:
                return 1 if result.get("needs_attention") else 0
    except (ValueError, OSError, DomainError, SQLAlchemyError) as error:
        print(
            json.dumps(
                {
                    "state": "failed",
                    "error_code": error.code
                    if isinstance(error, DomainError)
                    else "DEPENDENCY_UNAVAILABLE"
                    if isinstance(error, SQLAlchemyError)
                    else "CONFIGURATION_ERROR",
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
