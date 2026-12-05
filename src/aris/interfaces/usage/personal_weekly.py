"""Small current-owner facts from saved weekly reports, never a raw-history scan."""

from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract, AccessScope
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.sampling_coverage import NodeSamplingCoverage
from aris.modules.lyra.usage_history import UsageHistoryQuery
from aris.modules.nova.coverage_schedule_reader import (
    CoverageScheduleReader,
    WeeklyCoverageReportView,
)
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import ReportVersionRead


class PersonalWeeklyQuery(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    week: date = Field(ge=date.min + timedelta(days=1), le=date.max - timedelta(days=8))

    @field_validator("week")
    @classmethod
    def monday(cls, value: date) -> date:
        if value.weekday() != 0:
            raise ValueError("Choose the Monday of one saved natural week")
        return value


class PersonalSavedDay(AccessContract):
    day: date
    available: bool
    coverage: Literal["complete", "partial", "unknown", "missing"]
    recorded_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)


class PersonalSavedWeek(AccessContract):
    id: UUID
    original: ReportVersionReference
    version: ReportVersionRead
    timezone: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    saved_at: AwareDatetime
    coverage: Literal["complete", "partial", "unknown"]
    recorded_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)
    node_sampling_coverage: NodeSamplingCoverage | None
    days: tuple[PersonalSavedDay, ...] = Field(max_length=7)


class PersonalWeeklySummary(PersonalWeeklyQuery):
    assessment_scope: Literal["saved_personal_week"] = "saved_personal_week"
    quota_usage_available: Literal[False] = False
    state: Literal["saved", "not_saved"]
    report: PersonalSavedWeek | None
    read_at: AwareDatetime

    @model_validator(mode="after")
    def saved_result(self) -> "PersonalWeeklySummary":
        value = self.report
        if (self.state == "saved") != (value is not None):
            raise ValueError("Missing weekly reports must not contain invented totals")
        if value is not None and (
            value.start_at >= value.end_at
            or value.saved_at > self.read_at
            or value.end_at > self.read_at
            or tuple(day.day for day in value.days)
            != tuple(self.week + timedelta(days=index) for index in range(7))
            or (
                value.total_usage_microseconds is not None
                and (
                    value.coverage != "complete"
                    or value.total_usage_microseconds != value.recorded_microseconds
                )
            )
        ):
            raise ValueError("Saved personal week differs from its fixed report boundaries")
        return self


def capture_saved_week_in_transaction(
    reader: CoverageScheduleReader,
    session: Session,
    actor: ActorContext,
    query: PersonalWeeklyQuery,
    *,
    mode: Literal["mine", "node"],
    include_owner_usage: bool = False,
) -> tuple[PersonalSavedWeek, WeeklyCoverageReportView] | None:
    """The caller owns its namespace and current subject; domain reads recheck the scope."""
    # Enclose the exact local week for every IANA offset, then match
    # its saved Monday explicitly; no caller-selected report or owner.
    start = datetime.combine(query.week, time.min, UTC)
    page = reader.list_reports_in_transaction(
        session,
        actor,
        UsageHistoryQuery(
            node_id=query.node_id,
            start_at=start - timedelta(days=1),
            end_at=start + timedelta(days=8),
            timezone="UTC",
        ),
        mode=mode,
        limit=3,
    )
    matches = tuple(item for item in page.items if item.week == query.week)
    if len(matches) > 1:
        raise DomainError("CONFLICT", "Saved weekly report is ambiguous", 409)
    if matches:
        report = reader.report_in_transaction(
            session,
            actor,
            matches[0].id,
            node_id=query.node_id,
            mode=mode,
            include_owner_usage=include_owner_usage,
        )
        if (
            report.node_id != query.node_id
            or report.scope != mode
            or report.week != query.week
            or report.original is None
            or report.version is None
            or (mode == "mine" and any(row.owner_id != actor.actor_id for row in report.durations))
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Personal report differs", 503)
        daily = reader.daily_usage_in_transaction(
            session,
            actor,
            report.id,
            node_id=query.node_id,
            mode=mode,
            version=report.version,
        )
        if (
            daily.id != report.id
            or daily.scope != mode
            or daily.node_id != query.node_id
            or daily.timezone != report.timezone
            or daily.version != report.version
            or tuple(item.day for item in daily.days) != tuple(item.day for item in report.days)
            or len({item.day for item in daily.days}) != len(daily.days)
            or any(
                not query.week <= item.day < query.week + timedelta(days=7) for item in daily.days
            )
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Personal daily source differs", 503)
        by_day = {item.day: item for item in daily.days}
        days = []
        for offset in range(7):
            day = query.week + timedelta(days=offset)
            item = by_day.get(day)
            days.append(
                PersonalSavedDay(
                    day=day,
                    available=item.available if item else False,
                    coverage=item.coverage if item else "missing",
                    recorded_microseconds=item.verified_usage_microseconds if item else None,
                    retained_gap_microseconds=item.verified_retained_gap_microseconds
                    if item
                    else None,
                    session_microseconds=item.verified_session_microseconds if item else None,
                )
            )
        saved = PersonalSavedWeek(
            id=report.id,
            original=report.original,
            version=report.version,
            timezone=report.timezone,
            start_at=report.start_at,
            end_at=report.end_at,
            saved_at=report.saved_at,
            coverage=report.coverage,
            recorded_microseconds=report.verified_usage_microseconds,
            total_usage_microseconds=report.total_usage_microseconds,
            retained_gap_microseconds=report.verified_retained_gap_microseconds,
            session_microseconds=report.verified_session_microseconds,
            node_sampling_coverage=report.sampling_coverage,
            days=tuple(days),
        )
        return saved, report
    return None


class PersonalWeeklyQueries:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        node_ids: tuple[str, ...],
        reader: CoverageScheduleReader,
    ) -> None:
        if (
            not 1 <= len(node_ids) <= 8
            or len(set(node_ids)) != len(node_ids)
            or reader.sessions.kw.get("bind") is not sessions.kw.get("bind")
            or not reader.include_node_for_personal
        ):
            raise ValueError("Personal reports require the same configured saved-week reader")
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.sessions, self.namespace, self.node_ids, self.reader = (
            sessions,
            namespace,
            node_ids,
            reader,
        )

    def mine(
        self, context: ExternalCommandActor, query: PersonalWeeklyQuery
    ) -> PersonalWeeklySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = PersonalWeeklyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Personal report scope differs", 403)
        deadline = monotonic() + 5
        reader = self.reader
        try:
            with self.sessions() as session, session.no_autoflush:
                if session.get_bind().dialect.name == "postgresql":
                    session.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(session, 100, 1000, 5000)
                principal = reader.access.resolve_external_in_transaction(session, context.subject)
                if principal is None:
                    raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
                actor = ActorContext(actor_id=principal.user_id, request_id=context.request_id)
                reader.require_report_in_transaction(session, actor, query.node_id, "mine")
                captured = capture_saved_week_in_transaction(
                    reader, session, actor, query, mode="mine"
                )
                saved = captured[0] if captured is not None else None
                current = reader.access.resolve_external_in_transaction(session, context.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                reader.require_report_in_transaction(session, actor, query.node_id, "mine")
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Saved report read budget exceeded", 503
                    )
                return PersonalWeeklySummary(
                    **query.model_dump(),
                    state="saved" if saved is not None else "not_saved",
                    report=saved,
                    read_at=reader.clock(),
                )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved report database is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved personal report is inconsistent", 503
            ) from None
