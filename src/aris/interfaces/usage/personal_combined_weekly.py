"""One current owner reads exact saved personal weeks across explicit configured nodes."""

from datetime import timedelta
from time import monotonic
from typing import Literal, TypedDict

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
from aris.interfaces.usage.combined_weekly import CombinedWeeklyQuery
from aris.interfaces.usage.personal_weekly import (
    PersonalSavedWeek,
    PersonalWeeklyQuery,
    PersonalWeeklySummary,
    capture_saved_week_in_transaction,
)
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader


class PersonalNodeWeek(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    state: Literal["saved", "not_saved"]
    report: PersonalSavedWeek | None


class PersonalCombinedWeeklySummary(CombinedWeeklyQuery):
    assessment_scope: Literal["saved_combined_personal_week"] = "saved_combined_personal_week"
    quota_usage_available: Literal[False] = False
    state: Literal["saved", "partially_saved", "not_saved"]
    nodes: tuple[PersonalNodeWeek, ...] = Field(min_length=2, max_length=8)
    timezone: str | None
    recorded_microseconds: int | None = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    gap_scope: Literal["all_selected_nodes", "saved_subset", "not_assessed"]
    session_microseconds: int | None = Field(ge=0)
    read_at: AwareDatetime

    @model_validator(mode="after")
    def exact_personal_weeks(self) -> "PersonalCombinedWeeklySummary":
        if tuple(node.node_id for node in self.nodes) != self.node_ids:
            raise ValueError("Personal combined results differ from their selected nodes")
        for node in self.nodes:
            PersonalWeeklySummary(
                node_id=node.node_id,
                week=self.week,
                state=node.state,
                report=node.report,
                read_at=self.read_at,
            )
        reports = tuple(node.report for node in self.nodes if node.report is not None)
        expected = _totals(self.nodes)
        for key, value in expected.items():
            if getattr(self, key) != value:
                raise ValueError("Personal combined totals differ from their saved node sources")
        if reports:
            if len({report.timezone for report in reports}) != 1:
                raise ValueError("Saved personal calendars cannot be silently combined")
            bounds = calendar_boundaries(
                self.week, self.week + timedelta(days=6), reports[0].timezone
            )
            if any(
                (report.start_at, report.end_at) != (bounds[0], bounds[-1]) for report in reports
            ):
                raise ValueError("Personal node weeks require the same saved calendar bounds")
        return self


class _PersonalTotals(TypedDict):
    state: Literal["saved", "partially_saved", "not_saved"]
    timezone: str | None
    recorded_microseconds: int | None
    total_usage_microseconds: int | None
    retained_gap_microseconds: int | None
    gap_scope: Literal["all_selected_nodes", "saved_subset", "not_assessed"]
    session_microseconds: int | None


def _totals(nodes: tuple[PersonalNodeWeek, ...]) -> _PersonalTotals:
    reports = tuple(node.report for node in nodes if node.report is not None)
    known_gaps = tuple(report for report in reports if report.retained_gap_microseconds is not None)
    all_saved = len(reports) == len(nodes)
    all_gaps = len(known_gaps) == len(nodes)
    recorded = sum(report.recorded_microseconds for report in reports) if reports else None
    gaps = (
        sum(report.retained_gap_microseconds or 0 for report in known_gaps) if known_gaps else None
    )
    return dict(
        state="saved" if all_saved else "partially_saved" if reports else "not_saved",
        timezone=reports[0].timezone if reports else None,
        recorded_microseconds=recorded,
        total_usage_microseconds=sum(report.total_usage_microseconds or 0 for report in reports)
        if all_saved and all(report.total_usage_microseconds is not None for report in reports)
        else None,
        retained_gap_microseconds=gaps,
        gap_scope="all_selected_nodes"
        if all_gaps
        else "saved_subset"
        if known_gaps
        else "not_assessed",
        session_microseconds=recorded + gaps
        if all_gaps and recorded is not None and gaps is not None
        else None,
    )


class PersonalCombinedWeeklyQueries:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        node_ids: tuple[str, ...],
        reader: CoverageScheduleReader,
    ) -> None:
        if (
            not 2 <= len(node_ids) <= 8
            or len(set(node_ids)) != len(node_ids)
            or not reader.include_node_for_personal
            or reader.sessions.kw.get("bind") is not sessions.kw.get("bind")
        ):
            raise ValueError(
                "Personal combined weeks require one configured personal report database"
            )
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.sessions, self.namespace, self.node_ids, self.reader = (
            sessions,
            namespace,
            node_ids,
            reader,
        )

    def mine(
        self, context: ExternalCommandActor, query: CombinedWeeklyQuery
    ) -> PersonalCombinedWeeklySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = CombinedWeeklyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or not set(query.node_ids) <= set(self.node_ids):
            raise DomainError("PERMISSION_DENIED", "Personal combined scope differs", 403)
        reader, deadline = self.reader, monotonic() + 5
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                elif db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN"))
                transaction_budget(db, 100, 1000, 5000)
                principal = reader.access.resolve_external_in_transaction(db, context.subject)
                if principal is None:
                    raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
                actor = ActorContext(actor_id=principal.user_id, request_id=context.request_id)
                for node in query.node_ids:
                    reader.require_report_in_transaction(db, actor, node, "mine")
                nodes = []
                for node in query.node_ids:
                    captured = capture_saved_week_in_transaction(
                        reader,
                        db,
                        actor,
                        PersonalWeeklyQuery(node_id=node, week=query.week),
                        mode="mine",
                    )
                    saved = captured[0] if captured is not None else None
                    nodes.append(
                        PersonalNodeWeek(
                            node_id=node,
                            state="saved" if saved is not None else "not_saved",
                            report=saved,
                        )
                    )
                if len({node.report.timezone for node in nodes if node.report is not None}) > 1:
                    raise DomainError("CONFLICT", "Saved personal node calendars differ", 409)
                current = reader.access.resolve_external_in_transaction(db, context.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                for node in query.node_ids:
                    reader.require_report_in_transaction(db, actor, node, "mine")
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Personal combined read budget exceeded", 503
                    )
                return PersonalCombinedWeeklySummary(
                    **query.model_dump(),
                    nodes=tuple(nodes),
                    **_totals(tuple(nodes)),
                    read_at=reader.clock(),
                )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved personal combined database is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved personal combined reports are inconsistent", 503
            ) from None
