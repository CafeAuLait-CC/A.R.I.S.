"""The authenticated member's saved month, with no selectable owner or report source."""

from datetime import date
from typing import Literal

from pydantic import AwareDatetime, Field
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract, AccessScope
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.interfaces.usage.monthly_service import (
    MonthlyUsageQuery,
    MonthlyUsageSummary,
    PersonalMonthlyQuery,
    monthly_usage_for_subject,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader


class PersonalMonthDay(AccessContract):
    day: date
    state: Literal["saved", "not_saved", "not_closed"]
    coverage: Literal["complete", "partial", "unknown"] | None
    recorded_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)


class PersonalMonthlySummary(PersonalMonthlyQuery):
    assessment_scope: Literal["saved_personal_month"] = "saved_personal_month"
    quota_usage_available: Literal[False] = False
    timezone: str
    read_at: AwareDatetime
    source_month_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    saved_days: int = Field(ge=0, le=31)
    days: tuple[PersonalMonthDay, ...] = Field(min_length=28, max_length=31)
    recorded_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)

    @classmethod
    def from_saved(cls, value: MonthlyUsageSummary) -> "PersonalMonthlySummary":
        value = MonthlyUsageSummary.model_validate(value.model_dump(mode="json"))
        if value.mode != "mine":
            raise ValueError("A model personal month cannot project a node-wide result")
        fields = {
            "node_id",
            "month",
            "timezone",
            "read_at",
            "saved_days",
            "recorded_microseconds",
            "retained_gap_microseconds",
            "session_microseconds",
            "total_usage_microseconds",
        }
        return cls(
            **value.model_dump(include=fields),
            source_month_fingerprint=value.fingerprint,
            days=tuple(
                PersonalMonthDay.model_validate(
                    day.model_dump(include=set(PersonalMonthDay.model_fields))
                )
                for day in value.days
            ),
        )


class PersonalMonthlyQueries:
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
            raise ValueError("Personal months require one configured personal report calendar")
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.sessions, self.namespace, self.node_ids, self.reader = (
            sessions,
            namespace,
            node_ids,
            reader,
        )

    def mine(
        self, context: ExternalCommandActor, query: PersonalMonthlyQuery
    ) -> PersonalMonthlySummary:
        context = ExternalCommandActor.model_validate(context.model_dump(mode="json"))
        query = PersonalMonthlyQuery.model_validate(query.model_dump(mode="json"))
        if (context.subject.provider, context.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ) or query.node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Personal monthly scope differs", 403)
        value = monthly_usage_for_subject(
            self.sessions,
            self.reader,
            context.subject,
            context.request_id,
            MonthlyUsageQuery(**query.model_dump()),
        )
        return PersonalMonthlySummary.from_saved(value)
