"""Current-owner daily facts from retained summaries and their configured calendar."""

from datetime import date, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract, AccessScope
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import ReportVersionRead
from aris.modules.nova.saved_day_reader import selected_personal_day


class PersonalDailyQuery(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    day: date = Field(ge=date.min + timedelta(days=8), le=date.max - timedelta(days=8))


class PersonalSavedDailyTotals(AccessContract):
    snapshot_id: UUID
    source_summary_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    start_at: AwareDatetime
    end_at: AwareDatetime
    coverage: Literal["complete", "partial", "unknown"]
    recorded_microseconds: int = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)
    session_evidence_state: Literal["not_assessed", "partial", "assessed"]


class PersonalDailySummary(PersonalDailyQuery):
    assessment_scope: Literal["saved_personal_day"] = "saved_personal_day"
    quota_usage_available: Literal[False] = False
    state: Literal["saved", "not_saved"]
    timezone: str | None
    source: Literal["calendar_day", "saved_weekly_report", "not_saved"]
    original: ReportVersionReference | None
    version: ReportVersionRead | None
    report: PersonalSavedDailyTotals | None
    read_at: AwareDatetime

    @model_validator(mode="after")
    def exact_saved_day(self) -> "PersonalDailySummary":
        report = self.report
        if (
            (self.state == "saved") != (report is not None)
            or (self.source == "saved_weekly_report") != (self.original is not None)
            or (self.original is None) != (self.version is None)
        ):
            raise ValueError("Saved daily state differs from its exact source")
        if report is not None:
            if self.timezone is None or self.source == "not_saved":
                raise ValueError("Saved daily totals require their calendar")
            bounds = calendar_boundaries(self.day, self.day, self.timezone)
            if (
                (report.start_at, report.end_at) != (bounds[0], bounds[-1])
                or report.end_at > self.read_at
                or (
                    report.total_usage_microseconds is not None
                    and (
                        report.coverage != "complete"
                        or report.total_usage_microseconds != report.recorded_microseconds
                    )
                )
                or (report.retained_gap_microseconds is None)
                != (report.session_microseconds is None)
                or (
                    report.session_microseconds is not None
                    and report.session_microseconds
                    != (report.recorded_microseconds + (report.retained_gap_microseconds or 0))
                )
                or (report.session_evidence_state == "not_assessed")
                != (report.retained_gap_microseconds is None)
            ):
                raise ValueError("Saved daily totals differ from their calendar and coverage")
        return self


class PersonalDailyQueries:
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
            raise ValueError("Personal days require the same configured daily calendar")
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.sessions, self.namespace, self.node_ids, self.reader = (
            sessions,
            namespace,
            node_ids,
            reader,
        )

    def mine(
        self, context: ExternalCommandActor, query: PersonalDailyQuery
    ) -> PersonalDailySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = PersonalDailyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Personal daily scope differs", 403)
        reader, deadline = self.reader, monotonic() + 5
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1000, 5000)
                principal = reader.access.resolve_external_in_transaction(db, context.subject)
                if principal is None:
                    raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
                actor = ActorContext(actor_id=principal.user_id, request_id=context.request_id)
                selected = selected_personal_day(reader, db, actor, query.node_id, query.day)
                value = selected.summary
                report = (
                    PersonalSavedDailyTotals(
                        snapshot_id=value.snapshot_id,
                        source_summary_fingerprint=value.source_summary_fingerprint,
                        snapshot_fingerprint=value.snapshot_fingerprint,
                        start_at=value.query.start_at,
                        end_at=value.query.end_at,
                        coverage=value.coverage,
                        recorded_microseconds=value.verified_usage_microseconds,
                        total_usage_microseconds=value.total_usage_microseconds,
                        retained_gap_microseconds=value.verified_retained_gap_microseconds,
                        session_microseconds=value.verified_session_microseconds,
                        session_evidence_state=value.session_evidence_state,
                    )
                    if value
                    else None
                )
                current = reader.access.resolve_external_in_transaction(db, context.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                reader.require_report_in_transaction(db, actor, query.node_id, "mine")
                if monotonic() >= deadline:
                    raise DomainError("RETRYABLE_DATABASE_ERROR", "Daily read budget exceeded", 503)
                return PersonalDailySummary(
                    **query.model_dump(),
                    state="saved" if report is not None else "not_saved",
                    timezone=selected.timezone,
                    source=selected.source,
                    original=selected.original,
                    version=selected.version,
                    report=report,
                    read_at=reader.clock(),
                )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved daily database is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved personal day is inconsistent", 503
            ) from None
