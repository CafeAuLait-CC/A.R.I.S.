"""Authenticated existing-report reads and downloads; never schedules or generates."""

from datetime import date, timedelta
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, RootModel, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract, UserLabelQuery
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.usage.combined_week_export import combined_week_csv, combined_week_html
from aris.interfaces.usage.report import history_report
from aris.interfaces.usage.service import (
    CalendarWindow,
    UsageHistorySurface,
    UTCWindow,
)
from aris.interfaces.usage.weekly_daily_export import weekly_daily_csv, weekly_daily_html
from aris.interfaces.usage.weekly_daily_usage_export import weekly_daily_usage_csv
from aris.interfaces.usage.weekly_recorded_export import weekly_recorded_csv
from aris.modules.lyra.day_retention_preview import DayRetentionPreview
from aris.modules.lyra.ledger_window_read import MAX_LEDGER_WINDOW_INDEX_BYTES
from aris.modules.lyra.usage_history import UsageHistoryQuery, calendar_boundaries
from aris.modules.lyra.weekly_report_schemas import (
    StoredWeeklyReport,
    WeeklyReportCursor,
    WeeklyReportPage,
)
from aris.modules.nova.combined_coverage_week import CombinedCoverageWeek
from aris.modules.nova.coverage_report_directory import CoverageReportCursor, CoverageReportPage
from aris.modules.nova.coverage_schedule_reader import (
    WeeklyCoverageReportView,
    WeeklyDailySources,
    WeeklyDailyUsage,
)
from aris.modules.nova.report_selection import ReportVersionRead
from aris.modules.nova.weekly_plan_schemas import WeeklyPlanPage
from aris.modules.vega.target_schemas import GpuLabelQuery


class WeeklyUsageQuery(AccessContract):
    source: Literal["recorded", "daily_rollups"] = "recorded"
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["mine", "node"] = "mine"
    window: Annotated[CalendarWindow | UTCWindow, Field(discriminator="kind")]
    before: WeeklyReportCursor | CoverageReportCursor | None = None
    limit: int = Field(default=16, ge=1, le=32, strict=True)

    @model_validator(mode="after")
    def source_cursor(self) -> "WeeklyUsageQuery":
        expected = CoverageReportCursor if self.source == "daily_rollups" else WeeklyReportCursor
        if self.before is not None and not isinstance(self.before, expected):
            raise ValueError("Weekly directory cursor must match its source")
        return self


class WeeklyUsageRead(AccessContract):
    version: ReportVersionRead | None = None
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["mine", "node"] = "mine"
    id: UUID
    source: Literal["recorded", "daily_rollups"] = "recorded"
    include_labels: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def coverage_version(self) -> "WeeklyUsageRead":
        if self.version is not None and self.source != "daily_rollups":
            raise ValueError("Report versions apply to saved daily coverage reports")
        return self


class WeeklyCoverageDetail(AccessContract):
    view: WeeklyCoverageReportView
    labels: dict[str, str]


class CombinedWeeklyUsageRead(AccessContract):
    source: Literal["combined_daily_rollups"]
    week: date = Field(le=date.max - timedelta(days=7))
    expected_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @field_validator("week")
    @classmethod
    def monday(cls, value: date) -> date:
        if value.weekday() != 0:
            raise ValueError("Select the Monday of a natural week")
        return value


class WeeklyDailySourcesRead(AccessContract):
    version: ReportVersionRead | None = None
    source: Literal["daily_sources"]
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["mine", "node"] = "mine"
    id: UUID


class WeeklyDayRetentionRead(AccessContract):
    version: ReportVersionRead | None = None
    source: Literal["daily_retention_preview"]
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["node"] = "node"
    id: UUID
    keep_completed_weeks: int = Field(default=1, ge=1, le=52, strict=True)


class WeeklyDailyUsageRead(AccessContract):
    include_gpus: bool = Field(default=False, strict=True)
    version: ReportVersionRead | None = None
    source: Literal["daily_usage"]
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["mine", "node"] = "mine"
    id: UUID


class DailyGpuTime(AccessContract):
    index: int | None
    microseconds: int = Field(ge=0)


class WeeklyDeviceUsage(WeeklyDailyUsage):
    devices: dict[date, tuple[DailyGpuTime, ...]]


def _device_usage(
    surface: UsageHistorySurface, session: Session, usage: WeeklyDailyUsage
) -> WeeklyDeviceUsage:
    uuids = sorted({gpu for day in usage.days for gpu in day.gpu_microseconds})
    indices: dict[str, int] = {}
    if surface.gpu_labels is not None:
        for offset in range(0, len(uuids), 100):
            indices.update(
                {
                    label.gpu_uuid: label.index
                    for label in surface.gpu_labels.labels_in_transaction(
                        session, GpuLabelQuery(gpu_uuids=tuple(uuids[offset : offset + 100]))
                    )
                    if label.node_id == usage.node_id
                }
            )
    devices = {}
    for day in usage.days:
        if not day.available:
            continue
        devices[day.day] = tuple(
            DailyGpuTime(index=indices.get(gpu), microseconds=amount)
            for gpu, amount in sorted(day.gpu_microseconds.items(), key=lambda item: -item[1])
            if amount
        )
    return WeeklyDeviceUsage(**usage.model_dump(), devices=devices)


WeeklyReportRead = RootModel[
    WeeklyUsageRead
    | CombinedWeeklyUsageRead
    | WeeklyDailySourcesRead
    | WeeklyDayRetentionRead
    | WeeklyDailyUsageRead
]


class WeeklyPlanRead(AccessContract):
    node_id: str = Field(min_length=1, max_length=128)
    mode: Literal["mine", "node"] = "mine"


def weekly_plans(
    surface: UsageHistorySurface, authorization: str | None, request_id: str, query: WeeklyPlanRead
) -> WeeklyPlanPage:
    subject = surface.authenticator.authenticate(authorization)
    if query.node_id not in surface.node_ids:
        raise DomainError("PERMISSION_DENIED", "Node is outside this usage interface", 403)
    reader = surface.weekly_plans
    if reader is None:
        raise DomainError("USAGE_NOT_CONFIGURED", "Weekly plan reading is not enabled", 503)
    try:
        with surface.history.sessions() as session:
            transaction_budget(session, 100, 1000, 5000)
            principal = surface.history.access.resolve_external_in_transaction(session, subject)
            if principal is None:
                raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
            actor = ActorContext(actor_id=principal.user_id, request_id=request_id)
            result = reader.read_in_transaction(
                session, actor, node_id=query.node_id, mode=query.mode
            )
            current = surface.history.access.resolve_external_in_transaction(session, subject)
            if current is None or current.user_id != principal.user_id:
                raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
            return result
    except DBAPIError:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Weekly plan status is unavailable", 503
        ) from None


def _daily_report(
    surface: UsageHistorySurface,
    session: Session,
    actor: ActorContext,
    query: WeeklyUsageRead,
    output: Literal["json", "html", "csv"],
) -> WeeklyCoverageReportView | WeeklyCoverageDetail | bytes:
    reader = surface.coverage_plans
    if reader is None:
        raise DomainError("USAGE_NOT_CONFIGURED", "Coverage plan reading is not enabled", 503)
    deadline = monotonic() + surface.history.timeout_ms / 1000
    view = reader.report_in_transaction(
        session, actor, query.id, node_id=query.node_id, mode=query.mode, version=query.version
    )
    if query.include_labels and output != "json":
        raise DomainError("VALIDATION_ERROR", "Detailed labels are for on-screen reports", 422)
    result: WeeklyCoverageReportView | WeeklyCoverageDetail | bytes = view
    if output != "json" or query.include_labels:
        owners = tuple(
            sorted({owner for row in view.durations for owner in row.credited_owner_ids})
        )
        labels = {}
        for offset in range(0, len(owners), 128):
            labels.update(
                {
                    str(label.user_id): label.display_name
                    for label in surface.history.access.labels_in_transaction(
                        session, UserLabelQuery(user_ids=owners[offset : offset + 128])
                    )
                }
            )
        if output == "json":
            reader.require_report_in_transaction(session, actor, query.node_id, query.mode)
            if monotonic() >= deadline:
                raise DomainError(
                    "RETRYABLE_DATABASE_ERROR", "Weekly report read budget exceeded", 503
                )
            return WeeklyCoverageDetail(view=view, labels=labels)
        gpu_names = {}
        if surface.gpu_labels is not None:
            uuids = tuple(sorted({row.gpu_uuid for row in view.durations}))
            for offset in range(0, len(uuids), 100):
                gpu_names.update(
                    {
                        label.gpu_uuid: f"GPU {label.index}"
                        for label in surface.gpu_labels.labels_in_transaction(
                            session, GpuLabelQuery(gpu_uuids=uuids[offset : offset + 100])
                        )
                        if label.node_id == query.node_id
                    }
                )
        render = weekly_daily_html if output == "html" else weekly_daily_csv
        result = render(view, labels, gpu_names)
        if len(result) > MAX_LEDGER_WINDOW_INDEX_BYTES:
            raise DomainError("USAGE_REPORT_TOO_LARGE", "Choose a smaller weekly export", 503)
    reader.require_report_in_transaction(session, actor, query.node_id, query.mode)
    if monotonic() >= deadline:
        raise DomainError("RETRYABLE_DATABASE_ERROR", "Weekly export budget exceeded", 503)
    return result


def _combined_weekly_usage(
    surface: UsageHistorySurface,
    authorization: str | None,
    request_id: str,
    query: CombinedWeeklyUsageRead,
    output: Literal["json", "html", "csv"],
) -> CombinedCoverageWeek | bytes:
    subject = surface.authenticator.authenticate(authorization)
    reader = surface.coverage_plans
    if reader is None or not surface.combined_weekly_reports_configured:
        raise DomainError("USAGE_NOT_CONFIGURED", "Combined weekly report is unavailable", 503)
    deadline = monotonic() + surface.history.timeout_ms / 1000
    try:
        with surface.history.sessions() as session, session.no_autoflush:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            elif session.get_bind().dialect.name == "sqlite":
                session.execute(text("BEGIN"))
            transaction_budget(session, 100, 1000, surface.history.timeout_ms)
            principal = surface.history.access.resolve_external_in_transaction(session, subject)
            if principal is None:
                raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
            actor = ActorContext(actor_id=principal.user_id, request_id=request_id)
            report = reader.combined_report_in_transaction(
                session, actor, node_ids=surface.node_ids, week=query.week
            )

        result: CombinedCoverageWeek | bytes = report
        if output != "json":
            if query.expected_fingerprint != report.fingerprint:
                raise DomainError("CONFLICT", "Refresh the weekly report before exporting", 409)
            if not any(node.report_id for node in report.nodes):
                raise DomainError("NOT_FOUND", "No node report has been saved for this week", 404)
            export = combined_week_html if output == "html" else combined_week_csv
            result = export(report).encode()

        with surface.history.sessions() as session:
            transaction_budget(session, 100, 1000, surface.history.timeout_ms)
            current = surface.history.access.resolve_external_in_transaction(session, subject)
            if current is None or current.user_id != actor.actor_id:
                raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
            for node in surface.node_ids:
                reader.require_report_in_transaction(session, actor, node, "node")
        if monotonic() >= deadline:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Combined report timed out", 503)
        return result
    except DBAPIError:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Combined weekly report is unavailable", 503
        ) from None


def weekly_usage(
    surface: UsageHistorySurface,
    authorization: str | None,
    request_id: str,
    query: WeeklyUsageQuery
    | WeeklyUsageRead
    | CombinedWeeklyUsageRead
    | WeeklyDailySourcesRead
    | WeeklyDayRetentionRead
    | WeeklyDailyUsageRead,
    *,
    output: Literal["json", "html", "csv"] = "json",
) -> (
    WeeklyReportPage
    | CoverageReportPage
    | StoredWeeklyReport
    | WeeklyCoverageReportView
    | WeeklyCoverageDetail
    | WeeklyDailySources
    | DayRetentionPreview
    | WeeklyDailyUsage
    | CombinedCoverageWeek
    | bytes
):
    if isinstance(query, CombinedWeeklyUsageRead):
        return _combined_weekly_usage(surface, authorization, request_id, query, output)
    if isinstance(query, (WeeklyDailySourcesRead, WeeklyDayRetentionRead, WeeklyDailyUsageRead)):
        if output != "json" and not (isinstance(query, WeeklyDailyUsageRead) and output == "csv"):
            raise DomainError(
                "VALIDATION_ERROR", "This daily view does not support that format", 422
            )
        if query.node_id not in surface.node_ids or surface.coverage_plans is None:
            raise DomainError("PERMISSION_DENIED", "Weekly day links are unavailable", 403)
        subject = surface.authenticator.authenticate(authorization)
        try:
            with surface.history.sessions() as session:
                transaction_budget(session, 100, 1000, min(surface.history.timeout_ms, 3000))
                principal = surface.history.access.resolve_external_in_transaction(session, subject)
                if principal is None:
                    raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
                actor = ActorContext(actor_id=principal.user_id, request_id=request_id)
                links: WeeklyDailySources | DayRetentionPreview | WeeklyDailyUsage
                if isinstance(query, WeeklyDayRetentionRead):
                    links = surface.coverage_plans.day_retention_preview_in_transaction(
                        session,
                        actor,
                        query.id,
                        node_id=query.node_id,
                        keep_completed_weeks=query.keep_completed_weeks,
                        version=query.version,
                    )
                elif isinstance(query, WeeklyDailyUsageRead):
                    links = surface.coverage_plans.daily_usage_in_transaction(
                        session,
                        actor,
                        query.id,
                        node_id=query.node_id,
                        mode=query.mode,
                        version=query.version,
                        include_gpus=query.include_gpus and output == "json",
                    )
                    if query.include_gpus and output == "json":
                        links = _device_usage(surface, session, links)
                else:
                    links = surface.coverage_plans.daily_sources_in_transaction(
                        session,
                        actor,
                        query.id,
                        node_id=query.node_id,
                        mode=query.mode,
                        version=query.version,
                    )
                rendered = (
                    weekly_daily_usage_csv(links)
                    if isinstance(links, WeeklyDailyUsage) and output == "csv"
                    else links
                )
                after = surface.history.access.resolve_external_in_transaction(session, subject)
                if after is None or after.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                surface.coverage_plans.require_report_in_transaction(
                    session, actor, query.node_id, query.mode
                )
                return rendered
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Weekly day links are unavailable", 503
            ) from None
    subject = surface.authenticator.authenticate(authorization)
    if query.node_id not in surface.node_ids:
        raise DomainError("PERMISSION_DENIED", "Node is outside this usage interface", 403)
    reader = surface.weekly_reports
    daily = isinstance(query, WeeklyUsageRead) and query.source == "daily_rollups"
    daily_list = isinstance(query, WeeklyUsageQuery) and query.source == "daily_rollups"
    if reader is None and not (daily or daily_list):
        raise DomainError("USAGE_NOT_CONFIGURED", "Weekly report reading is not enabled", 503)
    try:
        with surface.history.sessions() as session:
            transaction_budget(session, 100, 1000, surface.history.timeout_ms)
            principal = surface.history.access.resolve_external_in_transaction(session, subject)
            if principal is None:
                raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
            actor = ActorContext(actor_id=principal.user_id, request_id=request_id)
            result: (
                WeeklyReportPage
                | CoverageReportPage
                | StoredWeeklyReport
                | WeeklyCoverageReportView
                | WeeklyCoverageDetail
                | bytes
            )
            if daily and isinstance(query, WeeklyUsageRead):
                result = _daily_report(surface, session, actor, query, output)
            elif isinstance(query, WeeklyUsageRead):
                if query.include_labels:
                    raise DomainError(
                        "VALIDATION_ERROR", "Labels require a daily coverage report", 422
                    )
                assert reader is not None
                if output == "json":
                    result = reader.read_in_transaction(
                        session, actor, query.id, node_id=query.node_id, mode=query.mode
                    )
                else:
                    report = reader.read_in_transaction(
                        session, actor, query.id, node_id=query.node_id, mode=query.mode
                    )
                    result = (
                        history_report(report.history, report.labels)
                        if output == "html"
                        else weekly_recorded_csv(report)
                    )
                    if len(result) > MAX_LEDGER_WINDOW_INDEX_BYTES:
                        raise DomainError(
                            "USAGE_REPORT_TOO_LARGE", "Choose a smaller weekly export", 503
                        )
                # Export rendering must not bypass a concurrent current permission change.
                reader.require_in_transaction(session, actor, query.node_id, query.mode)
            else:
                if output != "json":
                    raise DomainError("VALIDATION_ERROR", "Export requires an existing report", 422)
                if isinstance(query.window, CalendarWindow):
                    boundaries = calendar_boundaries(
                        query.window.start_date, query.window.end_date, query.window.timezone
                    )
                    start, end = boundaries[0], min(boundaries[-1], surface.history._now())
                else:
                    start, end = query.window.start_at, query.window.end_at
                try:
                    selection = UsageHistoryQuery(
                        node_id=query.node_id,
                        start_at=start,
                        end_at=end,
                        timezone=query.window.timezone,
                    )
                except ValueError:
                    raise DomainError(
                        "VALIDATION_ERROR", "Invalid weekly report date range", 422
                    ) from None
                if daily_list:
                    coverage_reader = surface.coverage_plans
                    if coverage_reader is None:
                        raise DomainError(
                            "USAGE_NOT_CONFIGURED", "Weekly coverage reports are unavailable", 503
                        )
                    assert query.before is None or isinstance(query.before, CoverageReportCursor)
                    result = coverage_reader.list_reports_in_transaction(
                        session,
                        actor,
                        selection,
                        mode=query.mode,
                        before=query.before,
                        limit=query.limit,
                    )
                else:
                    assert reader is not None
                    assert query.before is None or isinstance(query.before, WeeklyReportCursor)
                    result = reader.list_in_transaction(
                        session,
                        actor,
                        selection,
                        mode=query.mode,
                        before=query.before,
                        limit=query.limit,
                    )

            current = surface.history.access.resolve_external_in_transaction(session, subject)
            if current is None or current.user_id != principal.user_id:
                raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
            return result
    except DBAPIError:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Weekly report database is unavailable", 503
        ) from None
