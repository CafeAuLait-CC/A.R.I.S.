"""Administrator-only saved node totals; the personal query never selects another owner."""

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
from aris.interfaces.usage.personal_weekly import (
    PersonalSavedWeek,
    PersonalWeeklyQuery,
    PersonalWeeklySummary,
    capture_saved_week_in_transaction,
)
from aris.interfaces.usage.saved_node_access import require_saved_node_access
from aris.modules.nova.coverage_schedule_reader import (
    CoverageScheduleReader,
    WeeklyOwnerUsage,
)


class LabeledWeeklyOwnerUsage(WeeklyOwnerUsage):
    display_name: str = Field(min_length=1, max_length=256)


class SavedNodeWeek(PersonalSavedWeek):
    users: tuple[LabeledWeeklyOwnerUsage, ...] = Field(max_length=128)


class NodeWeeklySummary(PersonalWeeklyQuery):
    assessment_scope: Literal["saved_node_week"] = "saved_node_week"
    quota_usage_available: Literal[False] = False
    state: Literal["saved", "not_saved"]
    report: SavedNodeWeek | None
    read_at: AwareDatetime

    @model_validator(mode="after")
    def same_saved_totals(self) -> "NodeWeeklySummary":
        report = self.report
        PersonalWeeklySummary(
            node_id=self.node_id,
            week=self.week,
            state=self.state,
            report=PersonalSavedWeek.model_validate(report.model_dump(exclude={"users"}))
            if report
            else None,
            read_at=self.read_at,
        )
        if report is not None and (
            len({row.owner_id for row in report.users}) != len(report.users)
            or sum(row.recorded_microseconds for row in report.users)
            != report.recorded_microseconds
            or any(
                (row.retained_gap_microseconds is None)
                != (report.retained_gap_microseconds is None)
                or (row.session_microseconds is None) != (report.session_microseconds is None)
                or (
                    row.session_microseconds is not None
                    and row.session_microseconds
                    != row.recorded_microseconds + (row.retained_gap_microseconds or 0)
                )
                for row in report.users
            )
            or (
                report.retained_gap_microseconds is not None
                and sum(row.retained_gap_microseconds or 0 for row in report.users)
                != report.retained_gap_microseconds
            )
        ):
            raise ValueError("Saved node owner totals differ from their exact saved week")
        return self


class NodeWeeklyQueries:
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
            raise ValueError("Node reports require one configured saved-report database")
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

    def read(self, context: ExternalCommandActor, query: PersonalWeeklyQuery) -> NodeWeeklySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = PersonalWeeklyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node report scope differs", 403)
        deadline = monotonic() + 5
        reader = self.reader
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
                captured = capture_saved_week_in_transaction(
                    reader, db, actor, query, mode="node", include_owner_usage=True
                )
                saved = None
                if captured is not None:
                    totals, source = captured
                    if source.owner_usage is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Node owner summary is unavailable", 503
                        )
                    self._require(db, actor, query.node_id)
                    labels = (
                        {
                            value.user_id: value.display_name
                            for value in reader.access.labels_in_transaction(
                                db,
                                UserLabelQuery(
                                    user_ids=tuple(row.owner_id for row in source.owner_usage)
                                ),
                            )
                        }
                        if source.owner_usage
                        else {}
                    )
                    saved = SavedNodeWeek(
                        **totals.model_dump(),
                        users=tuple(
                            LabeledWeeklyOwnerUsage(
                                **row.model_dump(), display_name=labels.get(row.owner_id, "Unknown")
                            )
                            for row in source.owner_usage
                        ),
                    )
                current = reader.access.resolve_external_in_transaction(db, context.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
                self._require(db, actor, query.node_id)
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Saved node read budget exceeded", 503
                    )
                return NodeWeeklySummary(
                    **query.model_dump(),
                    state="saved" if saved else "not_saved",
                    report=saved,
                    read_at=reader.clock(),
                )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved node database is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved node report is inconsistent", 503
            ) from None
