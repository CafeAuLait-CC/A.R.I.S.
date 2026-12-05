"""Explicit saved-node summaries retain all selected-node permissions and missing states."""

from datetime import date, timedelta
from time import monotonic
from typing import Annotated, Literal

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
from aris.interfaces.usage.personal_weekly import PersonalWeeklyQuery
from aris.interfaces.usage.saved_node_access import require_saved_node_access
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.nova.combined_coverage_week import CombinedCoverageWeek
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import schedule_canonical, schedule_fingerprint

SelectedNode = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")]


class CombinedWeeklyQuery(AccessContract):
    node_ids: tuple[SelectedNode, ...] = Field(min_length=2, max_length=8)
    week: date = Field(ge=date.min + timedelta(days=1), le=date.max - timedelta(days=8))

    @field_validator("node_ids")
    @classmethod
    def exact_nodes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Select distinct nodes explicitly")
        return tuple(sorted(value))

    @field_validator("week")
    @classmethod
    def monday(cls, value: date) -> date:
        return PersonalWeeklyQuery.monday(value)


class CombinedWeeklySummary(CombinedWeeklyQuery):
    assessment_scope: Literal["saved_combined_node_week"] = "saved_combined_node_week"
    quota_usage_available: Literal[False] = False
    state: Literal["saved", "partially_saved", "not_saved"]
    report: CombinedCoverageWeek | None
    gap_scope: Literal["all_selected_nodes", "saved_subset", "not_assessed"]
    session_microseconds: int | None = Field(ge=0)
    read_at: AwareDatetime

    @model_validator(mode="after")
    def exact_saved_nodes(self) -> "CombinedWeeklySummary":
        report = self.report
        if report is None:
            if (
                self.state != "not_saved"
                or self.gap_scope != "not_assessed"
                or self.session_microseconds is not None
            ):
                raise ValueError("No saved reports cannot produce combined usage")
            return self
        present = tuple(node for node in report.nodes if node.report_id is not None)
        known_gaps = tuple(
            node for node in report.nodes if node.verified_retained_gap_microseconds is not None
        )
        state = "saved" if len(present) == len(self.node_ids) else "partially_saved"
        gap_scope = (
            "all_selected_nodes"
            if len(known_gaps) == len(self.node_ids)
            else "saved_subset"
            if known_gaps
            else "not_assessed"
        )
        bounds = calendar_boundaries(self.week, self.week + timedelta(days=6), report.timezone)
        session = (
            report.verified_usage_microseconds
            + sum(node.verified_retained_gap_microseconds or 0 for node in known_gaps)
            if gap_scope == "all_selected_nodes"
            else None
        )
        if (
            not present
            or self.state != state
            or self.gap_scope != gap_scope
            or self.session_microseconds != session
            or report.week != self.week
            or tuple(node.node_id for node in report.nodes) != self.node_ids
            or (report.start_at, report.end_at) != (bounds[0], bounds[-1])
            or report.end_at > self.read_at
            or report.verified_usage_microseconds
            != sum(node.verified_usage_microseconds or 0 for node in report.nodes)
            or any(
                (node.report_id is None) != (node.coverage == "missing") for node in report.nodes
            )
            or (
                report.total_usage_microseconds is not None
                and (report.coverage != "complete" or len(present) != len(self.node_ids))
            )
            or report.fingerprint
            != schedule_fingerprint(
                "combined_coverage_week", schedule_canonical(report, exclude={"fingerprint"})
            )
        ):
            raise ValueError("Combined facts differ from their exact saved node sources")
        return self


class CombinedWeeklyQueries:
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
            or reader.sessions.kw.get("bind") is not sessions.kw.get("bind")
        ):
            raise ValueError("Combined reports require configured distinct nodes in one database")
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.sessions, self.namespace, self.node_ids, self.reader = (
            sessions,
            namespace,
            node_ids,
            reader,
        )

    def read(
        self, context: ExternalCommandActor, query: CombinedWeeklyQuery
    ) -> CombinedWeeklySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = CombinedWeeklyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or not set(query.node_ids) <= set(self.node_ids):
            raise DomainError("PERMISSION_DENIED", "Combined saved report scope differs", 403)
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
                    require_saved_node_access(reader, db, actor, node)
                combined = reader.combined_report_in_transaction(
                    db, actor, node_ids=query.node_ids, week=query.week
                )
                current = reader.access.resolve_external_in_transaction(db, context.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                for node in query.node_ids:
                    require_saved_node_access(reader, db, actor, node)
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Combined read budget exceeded", 503
                    )
                count = sum(node.report_id is not None for node in combined.nodes)
                gaps = tuple(
                    node
                    for node in combined.nodes
                    if node.verified_retained_gap_microseconds is not None
                )
                scope = (
                    "all_selected_nodes"
                    if len(gaps) == len(query.node_ids)
                    else "saved_subset"
                    if gaps
                    else "not_assessed"
                )
                return CombinedWeeklySummary(
                    **query.model_dump(),
                    state="saved"
                    if count == len(query.node_ids)
                    else "partially_saved"
                    if count
                    else "not_saved",
                    report=combined if count else None,
                    gap_scope=scope if count else "not_assessed",
                    session_microseconds=combined.verified_usage_microseconds
                    + sum(node.verified_retained_gap_microseconds or 0 for node in gaps)
                    if scope == "all_selected_nodes"
                    else None,
                    read_at=reader.clock(),
                )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Combined saved database is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Combined saved reports are inconsistent", 503
            ) from None
