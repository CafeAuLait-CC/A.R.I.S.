"""Read configured plan identities only; no scheduling or worker-health authority."""

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessContract, AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_rollup import CoverageDuration
from aris.modules.lyra.day_retention_preview import (
    DayRetentionPreview,
    DayRetentionPreviewQuery,
    DayRetentionPreviewService,
    DayRetentionReference,
)
from aris.modules.lyra.report_storage import (
    DailyReportStorage,
    DailyReportStorageService,
    DailyStorageQuery,
    DailyStorageReference,
)
from aris.modules.lyra.reporting_status import (
    DailyReportingProgress,
    reporting_day_progress,
)
from aris.modules.lyra.sampling_coverage import NodeSamplingCoverage, sampling_coverage
from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.combined_coverage_week import CombinedCoverageWeek, combine_coverage_week
from aris.modules.nova.coverage_report_directory import (
    CoverageReportCursor,
    CoverageReportPage,
    daily_report_directory,
)
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoveragePeriodResult,
    CoverageScheduleStatus,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.daily_coverage_calendar import daily_coverage_targets
from aris.modules.nova.policy_history_record_repo import PolicyHistoricalReviewRepository
from aris.modules.nova.report_calendar import weekly_report_period
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import (
    ReportVersionRead,
    SelectedCoverageReport,
    select_report,
)


class DayDetailExternalReferences(AccessContract):
    historical_policy_samples: int = Field(ge=0)
    legacy_weekly_reports: int = Field(ge=0)


class WeeklyDayRetentionPreview(DayRetentionPreview):
    references: dict[UUID, DayDetailExternalReferences] = Field(max_length=7)


class WeeklyDailyUsageItem(AccessContract):
    # Device identities are resolved to node-local labels by the presenter only.
    gpu_microseconds: dict[str, int] = Field(default_factory=dict, exclude=True, repr=False)
    day: date
    snapshot_id: UUID
    available: bool
    coverage: Literal["complete", "partial", "unknown", "missing"]
    verified_usage_microseconds: int | None = Field(ge=0)
    verified_retained_gap_microseconds: int | None = Field(ge=0)
    verified_session_microseconds: int | None = Field(ge=0)


class WeeklyDailyUsage(AccessContract):
    version: ReportVersionRead | None = None
    id: UUID
    node_id: str
    scope: Literal["mine", "node"]
    timezone: str
    days: tuple[WeeklyDailyUsageItem, ...] = Field(max_length=7)


class CoveragePlanResultView(AccessContract):
    days: tuple["HistoricalCoverageDayView", ...] = Field(default=(), max_length=7)
    week: date
    snapshot_id: UUID | None
    report_id: UUID | None = None
    coverage: Literal["complete", "partial", "unknown"]
    saved_at: AwareDatetime


class DailyPlanDayView(AccessContract):
    storage: DailyReportStorage | None = None
    day: date
    scheduled_for: AwareDatetime
    saved: bool
    snapshot_id: UUID | None


class DailyPlanView(AccessContract):
    days: tuple[DailyPlanDayView, ...]
    next_day: date | None
    next_due_at: AwareDatetime | None
    state: Literal["scheduled", "pending", "delayed", "days_saved"]
    progress: DailyReportingProgress | None


class CoveragePlanView(AccessContract):
    id: UUID
    node_id: str
    timezone: str
    next_week: date
    next_due_at: AwareDatetime
    state: Literal["scheduled", "pending", "delayed"]
    last_result: CoveragePlanResultView | None
    worker_health: Literal["not_assessed"] = "not_assessed"
    daily: DailyPlanView | None = None


class CoveragePlanPage(AccessContract):
    items: tuple[CoveragePlanView, ...]
    read_at: AwareDatetime
    historical_results: tuple["HistoricalCoverageResultView", ...] = Field(default=(), max_length=8)


class HistoricalCoverageResultView(AccessContract):
    node_id: str
    report_id: UUID
    week: date
    timezone: str
    coverage: Literal["complete", "partial", "unknown"]
    saved_at: AwareDatetime
    days: tuple["HistoricalCoverageDayView", ...] = Field(default=(), max_length=7)


class HistoricalCoverageDayView(AccessContract):
    storage: DailyReportStorage | None = None
    day: date
    snapshot_id: UUID
    coverage: Literal["complete", "partial", "unknown"]


class WeeklyDailySources(AccessContract):
    version: ReportVersionRead | None = None
    assessment_scope: Literal["saved_weekly_daily_sources"] = "saved_weekly_daily_sources"
    id: UUID
    node_id: str
    scope: Literal["mine", "node"]
    week: date
    timezone: str
    days: tuple[HistoricalCoverageDayView, ...] = Field(max_length=7)


class WeeklyCoverageDate(AccessContract):
    day: date
    coverage: Literal["complete", "partial", "unknown"]


class WeeklyOwnerUsage(AccessContract):
    owner_id: UUID
    recorded_microseconds: int = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)


class WeeklyCoverageReportView(AccessContract):
    owner_usage: tuple[WeeklyOwnerUsage, ...] | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    sampling_coverage: NodeSamplingCoverage | None = None
    plan_id: UUID | None = None
    original: ReportVersionReference | None = None
    version: ReportVersionRead | None = None
    id: UUID
    node_id: str
    scope: Literal["mine", "node"]
    week: date
    timezone: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    saved_at: AwareDatetime
    coverage: Literal["complete", "partial", "unknown"]
    days: tuple[WeeklyCoverageDate, ...] = Field(max_length=7)
    verified_usage_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    verified_retained_gap_microseconds: int | None = Field(default=None, ge=0)
    verified_session_microseconds: int | None = Field(default=None, ge=0)
    durations: tuple[CoverageDuration, ...]


class CoverageScheduleReader:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plan_ids: tuple[UUID, ...],
        *,
        clock: Callable[[], datetime] | None = None,
        include_node_for_personal: bool = False,
        historical_plan_ids: tuple[UUID, ...] = (),
    ) -> None:
        readable = (*plan_ids, *historical_plan_ids)
        if not plan_ids or not 1 <= len(readable) <= 8 or len(set(readable)) != len(readable):
            raise ValueError("coverage status requires at most eight unique configured IDs")
        self.sessions, self.plan_ids = sessions, plan_ids
        self.historical_plan_ids = historical_plan_ids
        self.readable_plan_ids = readable
        self.clock = clock or (lambda: datetime.now(UTC))
        self.access = AccessService(sessions)
        self.include_node_for_personal = include_node_for_personal
        self.storage = DailyReportStorageService(sessions)

    @staticmethod
    def _request(actor: ActorContext, node_id: str, mode: Literal["mine", "node"]) -> AccessRequest:
        if mode not in ("mine", "node"):
            raise DomainError("VALIDATION_ERROR", "Invalid coverage plan view", 422)
        return AccessRequest(
            user_id=actor.actor_id,
            scope=AccessScope(type="node", id=node_id),
            permission="usage.read_own" if mode == "mine" else "usage.read_all",
        )

    def require_report_in_transaction(
        self, session: Session, actor: ActorContext, node_id: str, mode: Literal["mine", "node"]
    ) -> None:
        if mode == "mine" and not self.include_node_for_personal:
            raise DomainError("PERMISSION_DENIED", "Personal weekly results are unavailable", 403)
        self.access.require_in_transaction(session, self._request(actor, node_id, mode))

    def list_reports_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        query: UsageHistoryQuery,
        *,
        mode: Literal["mine", "node"],
        before: CoverageReportCursor | None = None,
        limit: int = 16,
    ) -> CoverageReportPage:
        return daily_report_directory(
            self, session, actor, query, mode=mode, before=before, limit=limit
        )

    def _published_report(
        self,
        session: Session,
        actor: ActorContext,
        id: UUID,
        *,
        node_id: str,
        mode: Literal["mine", "node"],
    ) -> DailyCoveragePeriodResult:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        self.require_report_in_transaction(session, actor, node_id, mode)
        repo = CoverageScheduleRepository(session)
        result = repo.daily_result(id)
        if (
            result is None
            or result.schedule_id not in self.readable_plan_ids
            or result.report.query.node_id != node_id
        ):
            raise DomainError("NOT_FOUND", "Weekly coverage report not found", 404)
        status = repo.get(result.schedule_id)
        if (
            status is None
            or not status.definition.daily_rollups
            or status.definition.fingerprint != result.definition_fingerprint
            or status.next_week <= result.week
            or status.definition.calendar.timezone != result.report.query.timezone
        ):
            raise DomainError("CONFLICT", "Weekly report schedule differs", 409)
        return result

    def report_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        id: UUID,
        *,
        node_id: str,
        mode: Literal["mine", "node"],
        version: ReportVersionRead | None = None,
        include_owner_usage: bool = False,
    ) -> WeeklyCoverageReportView:
        if type(include_owner_usage) is not bool or (include_owner_usage and mode != "node"):
            raise DomainError("VALIDATION_ERROR", "Owner summaries require a node report", 422)
        result = self._published_report(session, actor, id, node_id=node_id, mode=mode)
        selected = select_report(session, result, now=self.clock(), version=version)
        report = selected.report
        all_durations = selected.durations
        coverage = selected.coverage
        shared = selected.shared_days
        durations = tuple(
            selected_row
            for row in all_durations
            if (selected_row := row if mode == "node" else row.for_owner(actor.actor_id))
            is not None
        )
        verified = sum(row.microseconds for row in durations if row.state == "recorded")
        gaps = (
            sum(
                row.microseconds
                for row in report.session_evidence.retained
                if mode == "node" or row.owner_id == actor.actor_id
            )
            if report.session_evidence is not None
            else None
        )
        owner_usage = None
        if include_owner_usage:
            recorded: dict[UUID, int] = defaultdict(int)
            retained: dict[UUID, int] = defaultdict(int)
            for row in durations:
                for owner in row.credited_owner_ids:
                    recorded[owner] += row.microseconds
            if report.session_evidence is not None:
                for gap in report.session_evidence.retained:
                    retained[gap.owner_id] += gap.microseconds
            owners = recorded.keys() | retained.keys()
            if len(owners) > 128:
                raise DomainError("USAGE_REPORT_TOO_LARGE", "Saved report has too many owners", 503)
            owner_usage = tuple(
                WeeklyOwnerUsage(
                    owner_id=owner,
                    recorded_microseconds=recorded.get(owner, 0),
                    retained_gap_microseconds=retained.get(owner, 0) if gaps is not None else None,
                    session_microseconds=recorded.get(owner, 0) + retained.get(owner, 0)
                    if gaps is not None
                    else None,
                )
                for owner in sorted(owners, key=str)
            )
        self.require_report_in_transaction(session, actor, node_id, mode)
        return WeeklyCoverageReportView(
            owner_usage=owner_usage,
            sampling_coverage=sampling_coverage(all_durations),
            plan_id=result.schedule_id,
            original=ReportVersionReference(id=result.id, fingerprint=result.fingerprint),
            version=selected.version,
            id=id,
            node_id=node_id,
            scope=mode,
            week=result.week,
            timezone=report.query.timezone,
            start_at=report.start_at,
            end_at=report.end_at,
            saved_at=selected.saved_at,
            coverage=coverage,
            days=tuple(
                WeeklyCoverageDate(
                    day=source.day,
                    coverage=shared[source.day].coverage
                    if source.day in shared
                    else source.coverage,
                )
                for source in report.days
            ),
            verified_usage_microseconds=verified,
            total_usage_microseconds=verified if coverage == "complete" else None,
            verified_retained_gap_microseconds=gaps,
            verified_session_microseconds=verified + gaps if gaps is not None else None,
            durations=durations,
        )

    def daily_sources_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        id: UUID,
        *,
        node_id: str,
        mode: Literal["mine", "node"],
        version: ReportVersionRead | None = None,
    ) -> WeeklyDailySources:
        result = self._published_report(session, actor, id, node_id=node_id, mode=mode)
        selected = select_report(session, result, now=self.clock(), version=version)
        days = self._saved_days(session, actor, node_id, mode, selected.report.days)
        self.require_report_in_transaction(session, actor, node_id, mode)
        return WeeklyDailySources(
            version=selected.version,
            id=id,
            node_id=node_id,
            scope=mode,
            week=result.week,
            timezone=result.report.query.timezone,
            days=days,
        )

    def daily_usage_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        id: UUID,
        *,
        node_id: str,
        mode: Literal["mine", "node"],
        version: ReportVersionRead | None = None,
        include_gpus: bool = False,
    ) -> WeeklyDailyUsage:
        result = self._published_report(session, actor, id, node_id=node_id, mode=mode)
        selected = select_report(session, result, now=self.clock(), version=version)
        windows = UsageWindowReader(
            self.sessions, personal_node_projection=self.include_node_for_personal, clock=self.clock
        )
        windows.access = self.access
        summaries = SavedDailySummaryReader(windows).read_many_in_transaction(
            session,
            actor,
            tuple(day.snapshot_id for day in selected.report.days),
            node_id=node_id,
            mode=mode,
        )
        days = []
        shared = selected.shared_days
        for source in selected.report.days:
            value = summaries.get(source.snapshot_id)
            if value is not None and (
                value.source_summary_fingerprint != source.rollup_fingerprint
                or value.snapshot_fingerprint != source.snapshot_fingerprint
                or value.query.timezone != result.report.query.timezone
            ):
                raise DomainError(
                    "CONFLICT", "Daily usage differs from its saved week reference", 409
                )
            updated = shared.get(source.day)
            credits = (
                updated.verified_credits(actor.actor_id if mode == "mine" else None)
                if updated
                else ()
            )
            added = sum(row.microseconds for row in credits)
            gpu_times: dict[str, int] = defaultdict(int)
            if include_gpus and value is not None:
                for row in (*value.durations, *credits):
                    gpu_times[row.gpu_uuid] += row.microseconds
            days.append(
                WeeklyDailyUsageItem(
                    gpu_microseconds=gpu_times,
                    day=source.day,
                    snapshot_id=source.snapshot_id,
                    available=value is not None,
                    coverage=(updated.coverage if updated else value.coverage)
                    if value
                    else "missing",
                    verified_usage_microseconds=value.verified_usage_microseconds + added
                    if value
                    else None,
                    verified_retained_gap_microseconds=value.verified_retained_gap_microseconds
                    if value
                    else None,
                    verified_session_microseconds=value.verified_session_microseconds + added
                    if value and value.verified_session_microseconds is not None
                    else None,
                )
            )
        self.require_report_in_transaction(session, actor, node_id, mode)
        return WeeklyDailyUsage(
            version=selected.version,
            id=id,
            node_id=node_id,
            scope=mode,
            timezone=result.report.query.timezone,
            days=tuple(days),
        )

    def day_retention_preview_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        id: UUID,
        *,
        node_id: str,
        keep_completed_weeks: int,
        version: ReportVersionRead | None = None,
    ) -> WeeklyDayRetentionPreview:
        result = self._published_report(session, actor, id, node_id=node_id, mode="node")
        report = select_report(session, result, now=self.clock(), version=version).report
        view = DayRetentionPreviewService(self.sessions, clock=self.clock).read_in_transaction(
            session,
            actor,
            DayRetentionPreviewQuery(
                node_id=node_id,
                timezone=report.query.timezone,
                keep_completed_weeks=keep_completed_weeks,
                days=tuple(
                    DayRetentionReference(
                        day=day.day,
                        snapshot_id=day.snapshot_id,
                        expected_snapshot_fingerprint=day.snapshot_fingerprint,
                        expected_rollup_fingerprint=day.rollup_fingerprint,
                    )
                    for day in report.days
                ),
            ),
        )
        ids = tuple(day.snapshot_id for day in report.days)
        samples = PolicyHistoricalReviewRepository(session).snapshot_reference_counts(node_id, ids)
        weeks = CoverageScheduleRepository(session).snapshot_reference_counts(ids)
        self.require_report_in_transaction(session, actor, node_id, "node")
        return WeeklyDayRetentionPreview(
            **view.model_dump(),
            references={
                id: DayDetailExternalReferences(
                    historical_policy_samples=samples.get(id, 0),
                    legacy_weekly_reports=weeks.get(id, 0),
                )
                for id in ids
            },
        )

    def combined_report_in_transaction(
        self,
        session: Session,
        actor: ActorContext,
        *,
        node_ids: tuple[str, ...],
        week: date,
    ) -> CombinedCoverageWeek:
        for node in node_ids:
            self.require_report_in_transaction(session, actor, node, "node")
        repo = CoverageScheduleRepository(session)
        plans: dict[str, CoverageScheduleStatus] = {}
        for id in self.plan_ids:
            status = repo.get(id)
            if status is None or not status.definition.daily_rollups:
                continue
            node = status.definition.calendar.scope.id
            if node in node_ids:
                if node in plans:
                    raise DomainError("CONFLICT", "Multiple daily schedules for a node", 409)
                plans[node] = status
        if plans.keys() != set(node_ids):
            raise DomainError("USAGE_NOT_CONFIGURED", "Combined weekly report is unavailable", 503)
        timezones = {status.definition.calendar.timezone for status in plans.values()}
        if len(timezones) != 1:
            raise DomainError("CONFLICT", "Node report calendars differ", 409)
        reports: dict[
            str, DailyCoveragePeriodResult | CoveragePeriodResult | SelectedCoverageReport | None
        ] = dict.fromkeys(node_ids)
        for node, status in plans.items():
            definition = status.definition
            if week < definition.calendar.first_week:
                history = tuple(
                    prior
                    for prior in self._historical_plans(repo, status)
                    if prior.definition.calendar.first_week <= week
                )
                if history:
                    latest_start = max(item.definition.calendar.first_week for item in history)
                    selected = tuple(
                        item
                        for item in history
                        if item.definition.calendar.first_week == latest_start
                    )
                    if len(selected) != 1:
                        raise DomainError("CONFLICT", "Historical report calendars overlap", 409)
                    try:
                        reports[node] = repo.published_daily_week(
                            selected[0].definition, week, status=selected[0]
                        )
                    except DomainError as error:
                        if error.code != "NOT_FOUND":
                            raise
                    if reports[node] is not None:
                        continue
                # The original snapshot plan shares the calendar identity, including the node.
                predecessor = definition.model_copy(
                    update={"daily_rollups": None, "session_occupancy": None}
                )
                archived = repo.get(predecessor.id)
                if archived is not None and week >= archived.definition.calendar.first_week:
                    calendar = archived.definition.calendar.model_copy(
                        update={"first_week": definition.calendar.first_week}
                    )
                    if calendar != definition.calendar:
                        raise DomainError("CONFLICT", "Archived node report calendar differs", 409)
                    reports[node] = repo.published_snapshot_week(archived, week)
                continue
            try:
                reports[node] = repo.published_daily_week(definition, week, status=status)
            except DomainError as error:
                if error.code != "NOT_FOUND":
                    raise
        try:
            for node, result in reports.items():
                if isinstance(result, DailyCoveragePeriodResult):
                    reports[node] = select_report(session, result, now=self.clock())
            return combine_coverage_week(week, timezones.pop(), reports)
        except ValueError:
            raise DomainError(
                "CONFLICT", "Saved node reports differ from the calendar", 409
            ) from None

    def _historical_plans(
        self, repo: CoverageScheduleRepository, active: CoverageScheduleStatus
    ) -> tuple[CoverageScheduleStatus, ...]:
        current = active.definition
        result = []
        for id in self.historical_plan_ids:
            prior = repo.get(id)
            if prior is None or prior.definition.calendar.scope != current.calendar.scope:
                continue
            definition = prior.definition
            calendar = definition.calendar.model_copy(
                update={
                    "namespace": current.calendar.namespace,
                    "first_week": current.calendar.first_week,
                }
            )
            if (
                not definition.daily_rollups
                or calendar != current.calendar
                or definition.calendar.first_week >= current.calendar.first_week
                or (definition.configuration.trace.agent_id, definition.configuration.trace.node_id)
                != (current.configuration.trace.agent_id, current.configuration.trace.node_id)
            ):
                raise DomainError("CONFLICT", "Historical node report calendar differs", 409)
            result.append(prior)
        return tuple(result)

    def read_in_transaction(
        self, session: Session, actor: ActorContext, *, node_id: str, mode: Literal["mine", "node"]
    ) -> CoveragePlanPage:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        request = self._request(actor, node_id, mode)
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("coverage status clock requires timezone")
        now = now.astimezone(UTC)
        deadline = monotonic() + 3
        try:
            transaction_budget(session, 100, 1000, 3000)
            self.access.require_in_transaction(session, request)
            repo = CoverageScheduleRepository(session)
            items = []
            historical = []
            for id in self.plan_ids:
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Coverage status budget exceeded", 503
                    )
                status = repo.get(id)
                if status is None:
                    continue
                plan = status.definition.calendar
                own = plan.report_type == "usage.mine" and plan.owner_id == actor.actor_id
                node = plan.report_type == "usage.node"
                if plan.scope.id != node_id:
                    continue
                if mode == "node" and not node:
                    continue
                if mode == "mine" and not (own or (self.include_node_for_personal and node)):
                    continue
                due = weekly_report_period(plan, status.next_week).scheduled_for
                prior = repo.last_result(status)
                last_result = None
                if isinstance(prior, DailyCoveragePeriodResult):
                    last_result = CoveragePlanResultView(
                        week=prior.week,
                        snapshot_id=None,
                        report_id=prior.id,
                        coverage=prior.report.coverage,
                        saved_at=prior.created_at,
                        days=self._saved_days(session, actor, node_id, mode, prior.report.days),
                    )
                elif prior is not None:
                    last_result = CoveragePlanResultView(
                        week=prior.week,
                        snapshot_id=prior.snapshot_id,
                        coverage=prior.coverage,
                        saved_at=prior.created_at,
                    )
                items.append(
                    CoveragePlanView(
                        id=id,
                        node_id=node_id,
                        timezone=plan.timezone,
                        next_week=status.next_week,
                        next_due_at=due,
                        state="delayed"
                        if now >= due + timedelta(minutes=30)
                        else "pending"
                        if now >= due
                        else "scheduled",
                        last_result=last_result,
                        daily=self._daily_status(session, actor, status, now, mode)
                        if status.definition.daily_rollups
                        else None,
                    )
                )
                for history_status in self._historical_plans(repo, status):
                    result = repo.last_result(history_status)
                    if not isinstance(result, DailyCoveragePeriodResult):
                        continue
                    if result.week >= plan.first_week:
                        raise DomainError(
                            "CONFLICT", "Historical report overlaps current calendar", 409
                        )
                    historical.append(
                        HistoricalCoverageResultView(
                            node_id=node_id,
                            report_id=result.id,
                            week=result.week,
                            timezone=plan.timezone,
                            coverage=result.report.coverage,
                            saved_at=result.created_at,
                            days=self._saved_days(
                                session, actor, node_id, mode, result.report.days
                            ),
                        )
                    )
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Coverage status budget exceeded", 503
                    )
            self.access.require_in_transaction(session, request)
            if len({item.report_id for item in historical}) != len(historical):
                raise DomainError("CONFLICT", "Historical weekly reports are ambiguous", 409)
            return CoveragePlanPage(
                items=tuple(items), read_at=now, historical_results=tuple(historical)
            )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Coverage plan status is unavailable", 503
            ) from None

    def _saved_days(
        self,
        session: Session,
        actor: ActorContext,
        node_id: str,
        mode: Literal["mine", "node"],
        sources: tuple[WeeklySourceDay, ...],
    ) -> tuple[HistoricalCoverageDayView, ...]:
        if not sources:
            return ()
        storage = self.storage.read_in_transaction(
            session,
            actor,
            DailyStorageQuery(
                node_id=node_id,
                mode=mode,
                days=tuple(
                    DailyStorageReference(
                        snapshot_id=day.snapshot_id,
                        expected_snapshot_fingerprint=day.snapshot_fingerprint,
                        expected_rollup_fingerprint=day.rollup_fingerprint,
                    )
                    for day in sources
                ),
            ),
        )
        return tuple(
            HistoricalCoverageDayView(
                day=day.day,
                snapshot_id=day.snapshot_id,
                coverage=day.coverage,
                storage=storage[day.snapshot_id],
            )
            for day in sources
        )

    def _daily_status(
        self,
        session: Session,
        actor: ActorContext,
        status: CoverageScheduleStatus,
        now: datetime,
        mode: Literal["mine", "node"],
    ) -> DailyPlanView:
        definition = status.definition
        targets = daily_coverage_targets(definition, status.next_week)
        storage = self.storage.read_in_transaction(
            session,
            actor,
            DailyStorageQuery(
                node_id=definition.calendar.scope.id,
                mode=mode,
                days=tuple(
                    DailyStorageReference(snapshot_id=target.snapshot_id) for target in targets
                ),
            ),
        )
        saved = frozenset(id for id, value in storage.items() if value.daily_summary_available)
        current = next((target for target in targets if target.snapshot_id not in saved), None)
        progress = None
        state: Literal["scheduled", "pending", "delayed", "days_saved"] = "days_saved"
        if current is not None:
            due = current.scheduled_for
            state = (
                "delayed"
                if now >= due + timedelta(minutes=30)
                else "pending"
                if now >= due
                else "scheduled"
            )
            if now >= due:
                progress = reporting_day_progress(
                    session,
                    current.plan_id,
                    current.query,
                    definition.configuration.fingerprint,
                    read_at=now,
                )
        return DailyPlanView(
            days=tuple(
                DailyPlanDayView(
                    day=target.day,
                    scheduled_for=target.scheduled_for,
                    saved=target.snapshot_id in saved,
                    snapshot_id=target.snapshot_id if target.snapshot_id in saved else None,
                    storage=storage[target.snapshot_id] if target.snapshot_id in saved else None,
                )
                for target in targets
            ),
            next_day=current.day if current else None,
            next_due_at=current.scheduled_for if current else None,
            state=state,
            progress=progress,
        )
