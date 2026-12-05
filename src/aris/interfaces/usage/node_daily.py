"""An administrator reads one saved node calendar day and bounded owner totals."""

from time import monotonic
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessScope, UserLabelQuery
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.usage.personal_daily import (
    PersonalDailyQuery,
    PersonalDailySummary,
    PersonalSavedDailyTotals,
)
from aris.interfaces.usage.saved_node_access import require_saved_node_access
from aris.modules.lyra.saved_daily_summary import DailyOwnerUsage
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import ReportVersionRead
from aris.modules.nova.saved_day_reader import selected_node_day


class LabeledDailyOwnerUsage(DailyOwnerUsage):
    display_name: str = Field(min_length=1, max_length=256)


class SavedNodeDay(PersonalSavedDailyTotals):
    users: tuple[LabeledDailyOwnerUsage, ...] = Field(max_length=128)

    @model_validator(mode="after")
    def exact_owner_totals(self) -> "SavedNodeDay":
        if (
            len({row.owner_id for row in self.users}) != len(self.users)
            or sum(row.recorded_microseconds for row in self.users) != self.recorded_microseconds
            or any(
                (row.retained_gap_microseconds is None) != (self.retained_gap_microseconds is None)
                or (row.session_microseconds is None) != (self.session_microseconds is None)
                or (
                    row.session_microseconds is not None
                    and row.session_microseconds
                    != row.recorded_microseconds + (row.retained_gap_microseconds or 0)
                )
                for row in self.users
            )
            or (
                self.retained_gap_microseconds is not None
                and sum(row.retained_gap_microseconds or 0 for row in self.users)
                != self.retained_gap_microseconds
            )
        ):
            raise ValueError("Saved owner totals differ from the same node calendar day")
        return self


class NodeDailySummary(PersonalDailyQuery):
    assessment_scope: Literal["saved_node_day"] = "saved_node_day"
    quota_usage_available: Literal[False] = False
    state: Literal["saved", "not_saved"]
    timezone: str | None
    source: Literal["calendar_day", "saved_weekly_report", "not_saved"]
    original: ReportVersionReference | None
    version: ReportVersionRead | None
    report: SavedNodeDay | None
    read_at: AwareDatetime

    @model_validator(mode="after")
    def exact_saved_day(self) -> "NodeDailySummary":
        value = self.model_dump(exclude={"assessment_scope", "report"})
        PersonalDailySummary(
            **value,
            report=PersonalSavedDailyTotals.model_validate(
                self.report.model_dump(exclude={"users"})
            )
            if self.report is not None
            else None,
        )
        return self


class NodeDailyQueries:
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
        ):
            raise ValueError("Node days require the same configured daily calendar database")
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.sessions, self.namespace, self.node_ids, self.reader = (
            sessions,
            namespace,
            node_ids,
            reader,
        )

    def _require(self, db: Session, actor: ActorContext, node: str) -> None:
        require_saved_node_access(self.reader, db, actor, node)

    def read(self, context: ExternalCommandActor, query: PersonalDailyQuery) -> NodeDailySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = PersonalDailyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node daily scope differs", 403)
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
                self._require(db, actor, query.node_id)
                selected = selected_node_day(reader, db, actor, query.node_id, query.day)
                value = selected.summary
                report = None
                if value is not None:
                    if value.owner_usage is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Node daily owner summary is unavailable", 503
                        )
                    self._require(db, actor, query.node_id)
                    labels = (
                        {
                            row.user_id: row.display_name
                            for row in reader.access.labels_in_transaction(
                                db,
                                UserLabelQuery(
                                    user_ids=tuple(row.owner_id for row in value.owner_usage)
                                ),
                            )
                        }
                        if value.owner_usage
                        else {}
                    )
                    report = SavedNodeDay(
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
                        users=tuple(
                            LabeledDailyOwnerUsage(
                                **row.model_dump(), display_name=labels.get(row.owner_id, "Unknown")
                            )
                            for row in value.owner_usage
                        ),
                    )
                current = reader.access.resolve_external_in_transaction(db, context.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                self._require(db, actor, query.node_id)
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Node daily read budget exceeded", 503
                    )
                return NodeDailySummary(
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
                "DEPENDENCY_UNAVAILABLE", "Saved node daily database is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved node day is inconsistent", 503
            ) from None
