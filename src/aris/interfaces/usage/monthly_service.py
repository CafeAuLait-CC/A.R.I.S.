"""A bounded, point-in-time month of saved daily totals; never rebuilds usage."""

import calendar
import hashlib
import json
from datetime import date, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessContract, ExternalSubject
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.usage.saved_node_access import require_saved_node_access
from aris.interfaces.usage.service import UsageGpuLabels, UsageHistorySurface
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.report_correction_schemas import ReportVersionReference
from aris.modules.nova.report_selection import ReportVersionRead
from aris.modules.nova.saved_day_reader import SelectedSavedDay, selected_saved_days
from aris.modules.vega.target_schemas import GpuLabelQuery


class PersonalMonthlyQuery(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    month: date = Field(ge=date(1970, 1, 1), le=date(9998, 12, 1))

    @field_validator("month")
    @classmethod
    def first_day(cls, value: date) -> date:
        if value.day != 1:
            raise ValueError("Select the first date of a calendar month")
        return value


class MonthlyUsageQuery(PersonalMonthlyQuery):
    mode: Literal["mine", "node"] = "mine"
    expected_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class MonthlyUsageDay(AccessContract):
    day: date
    state: Literal["saved", "not_saved", "not_closed"]
    coverage: Literal["complete", "partial", "unknown"] | None
    snapshot_id: UUID | None
    snapshot_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    source_summary_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    original: ReportVersionReference | None
    version: ReportVersionRead | None
    recorded_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)

    @model_validator(mode="after")
    def saved_totals(self) -> "MonthlyUsageDay":
        saved = self.state == "saved"
        if (
            saved != (self.recorded_microseconds is not None)
            or saved != (self.coverage is not None)
            or saved != (self.snapshot_id is not None)
            or saved != (self.snapshot_fingerprint is not None)
            or saved != (self.source_summary_fingerprint is not None)
            or (self.original is None) != (self.version is None)
            or (self.retained_gap_microseconds is None) != (self.session_microseconds is None)
            or (
                self.session_microseconds is not None
                and (
                    not saved
                    or self.session_microseconds
                    != (self.recorded_microseconds or 0) + (self.retained_gap_microseconds or 0)
                )
            )
        ):
            raise ValueError("Monthly day differs from its saved source")
        return self


class MonthlyUsageSummary(MonthlyUsageQuery):
    expected_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    assessment_scope: Literal["saved_calendar_month"] = "saved_calendar_month"
    quota_usage_available: Literal[False] = False
    timezone: str
    read_at: AwareDatetime
    saved_days: int = Field(ge=0, le=31)
    days: tuple[MonthlyUsageDay, ...] = Field(min_length=28, max_length=31)
    recorded_microseconds: int | None = Field(ge=0)
    retained_gap_microseconds: int | None = Field(ge=0)
    session_microseconds: int | None = Field(ge=0)
    total_usage_microseconds: int | None = Field(ge=0)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json", exclude={"fingerprint", "read_at"}),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(b"aris.saved.monthly_usage\x00" + raw.encode()).hexdigest()

    @model_validator(mode="after")
    def exact_month(self) -> "MonthlyUsageSummary":
        count = calendar.monthrange(self.month.year, self.month.month)[1]
        saved = tuple(row for row in self.days if row.state == "saved")
        recorded = sum(row.recorded_microseconds or 0 for row in saved) if saved else None
        gaps = (
            sum(row.retained_gap_microseconds or 0 for row in saved)
            if saved and all(row.retained_gap_microseconds is not None for row in saved)
            else None
        )
        if (
            tuple(row.day for row in self.days)
            != tuple(self.month + timedelta(days=i) for i in range(count))
            or self.saved_days != len(saved)
            or self.fingerprint != self.content_fingerprint()
            or self.recorded_microseconds != recorded
            or self.retained_gap_microseconds != gaps
            or self.session_microseconds
            != (recorded + gaps if recorded is not None and gaps is not None else None)
            or self.total_usage_microseconds
            != (
                recorded
                if len(saved) == count and all(r.coverage == "complete" for r in saved)
                else None
            )
        ):
            raise ValueError("Monthly subtotal differs from its saved calendar days")
        return self


class MonthlyDayQuery(PersonalMonthlyQuery):
    mode: Literal["mine", "node"] = "mine"
    timezone: str = Field(min_length=1, max_length=128)
    expected_day: MonthlyUsageDay

    @model_validator(mode="after")
    def saved_day_in_month(self) -> "MonthlyDayQuery":
        if self.expected_day.day.replace(day=1) != self.month or self.expected_day.state != "saved":
            raise ValueError("Select a saved day from this month")
        return self


class MonthlyDayGpu(AccessContract):
    gpu_uuid: str = Field(min_length=1, max_length=128)
    index: int | None = Field(default=None, ge=0)
    recorded_microseconds: int = Field(ge=0)


class MonthlyDayDetails(AccessContract):
    node_id: str
    mode: Literal["mine", "node"]
    month: date
    timezone: str
    read_at: AwareDatetime
    day: MonthlyUsageDay
    gpus: tuple[MonthlyDayGpu, ...] = Field(max_length=128)

    @model_validator(mode="after")
    def exact_day_totals(self) -> "MonthlyDayDetails":
        if (
            self.day.state != "saved"
            or self.day.day.replace(day=1) != self.month
            or len({row.gpu_uuid for row in self.gpus}) != len(self.gpus)
            or sum(row.recorded_microseconds for row in self.gpus) != self.day.recorded_microseconds
        ):
            raise ValueError("GPU totals differ from this saved day")
        return self


def monthly_day_value(row: SelectedSavedDay, today: date) -> MonthlyUsageDay:
    summary = row.summary
    return MonthlyUsageDay(
        day=row.day,
        state="saved" if summary else "not_closed" if row.day >= today else "not_saved",
        coverage=summary.coverage if summary else None,
        snapshot_id=summary.snapshot_id if summary else None,
        snapshot_fingerprint=summary.snapshot_fingerprint if summary else None,
        source_summary_fingerprint=summary.source_summary_fingerprint if summary else None,
        original=row.original,
        version=row.version,
        recorded_microseconds=summary.verified_usage_microseconds if summary else None,
        retained_gap_microseconds=summary.verified_retained_gap_microseconds if summary else None,
        session_microseconds=summary.verified_session_microseconds if summary else None,
    )


def _current_access(
    sessions: sessionmaker[Session],
    reader: CoverageScheduleReader,
    subject: ExternalSubject,
    actor: ActorContext,
    query: MonthlyUsageQuery | MonthlyDayQuery,
    deadline: float,
) -> None:
    # A fresh transaction must not hide a revocation behind the saved-source snapshot.
    with sessions() as db, db.no_autoflush:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
        transaction_budget(db, 100, 1000, 1000)
        after = reader.access.resolve_external_in_transaction(db, subject)
        if after is None or after.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "Current identity differs", 403)
        if query.mode == "node":
            require_saved_node_access(reader, db, actor, query.node_id)
        else:
            reader.require_report_in_transaction(db, actor, query.node_id, query.mode)
        if monotonic() >= deadline:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Monthly read budget exceeded", 503)


def monthly_usage(
    surface: UsageHistorySurface,
    authorization: str | None,
    request_id: str,
    query: MonthlyUsageQuery,
) -> MonthlyUsageSummary:
    query = MonthlyUsageQuery.model_validate(query.model_dump(mode="json"))
    subject = surface.authenticator.authenticate(authorization)
    reader = surface.coverage_plans
    if query.node_id not in surface.node_ids or reader is None or surface.daily_summaries is None:
        raise DomainError("PERMISSION_DENIED", "Saved monthly scope is unavailable", 403)
    return monthly_usage_for_subject(surface.history.sessions, reader, subject, request_id, query)


def monthly_day(
    surface: UsageHistorySurface,
    authorization: str | None,
    request_id: str,
    query: MonthlyDayQuery,
) -> MonthlyDayDetails:
    query = MonthlyDayQuery.model_validate(query.model_dump(mode="json"))
    subject = surface.authenticator.authenticate(authorization)
    reader = surface.coverage_plans
    if query.node_id not in surface.node_ids or reader is None or surface.daily_summaries is None:
        raise DomainError("PERMISSION_DENIED", "Saved monthly scope is unavailable", 403)
    return monthly_day_for_subject(
        surface.history.sessions, reader, subject, request_id, query, surface.gpu_labels
    )


def monthly_day_for_subject(
    sessions: sessionmaker[Session],
    reader: CoverageScheduleReader,
    subject: ExternalSubject,
    request_id: str,
    query: MonthlyDayQuery,
    gpu_labels: UsageGpuLabels | None = None,
) -> MonthlyDayDetails:
    if reader.sessions.kw.get("bind") is not sessions.kw.get("bind"):
        raise ValueError("Monthly day reading requires one configured database")
    query = MonthlyDayQuery.model_validate(query.model_dump(mode="json"))
    subject = ExternalSubject.model_validate(subject.model_dump(mode="json"))
    deadline = monotonic() + 8
    try:
        with sessions() as db, db.no_autoflush:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            transaction_budget(db, 100, 1500, 7000)
            principal = reader.access.resolve_external_in_transaction(db, subject)
            if principal is None:
                raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
            actor = ActorContext(actor_id=principal.user_id, request_id=request_id)
            if query.mode == "node":
                require_saved_node_access(reader, db, actor, query.node_id)
            read_at = reader.clock()
            (selected,) = selected_saved_days(
                reader,
                db,
                actor,
                query.node_id,
                (query.expected_day.day,),
                mode=query.mode,
                include_owner_usage=False,
            )
            if selected.summary is None or selected.timezone != query.timezone:
                raise DomainError("CONFLICT", "Selected daily source changed; query again", 409)
            day = monthly_day_value(selected, read_at.astimezone(ZoneInfo(query.timezone)).date())
            if day != query.expected_day:
                raise DomainError("CONFLICT", "Selected daily source changed; query again", 409)
            amounts: dict[str, int] = {}
            for row in selected.summary.durations:
                amounts[row.gpu_uuid] = amounts.get(row.gpu_uuid, 0) + row.microseconds
            if len(amounts) > 128:
                raise DomainError("USAGE_REPORT_TOO_LARGE", "Selected day has too many GPUs", 503)
            indices = {}
            ids = tuple(sorted(amounts))
            if gpu_labels is not None:
                for offset in range(0, len(ids), 100):
                    indices.update(
                        {
                            label.gpu_uuid: label.index
                            for label in gpu_labels.labels_in_transaction(
                                db, GpuLabelQuery(gpu_uuids=ids[offset : offset + 100])
                            )
                            if label.node_id == query.node_id
                        }
                    )
            result = MonthlyDayDetails(
                node_id=query.node_id,
                mode=query.mode,
                month=query.month,
                timezone=query.timezone,
                read_at=read_at,
                day=day,
                gpus=tuple(
                    MonthlyDayGpu(
                        gpu_uuid=id, index=indices.get(id), recorded_microseconds=amounts[id]
                    )
                    for id in sorted(amounts, key=lambda id: (indices.get(id, 2**31), id))
                ),
            )
        _current_access(sessions, reader, subject, actor, query, deadline)
        return result
    except DBAPIError:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Saved daily database is unavailable", 503
        ) from None
    except (ValueError, TypeError, RecursionError):
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Saved daily sources are inconsistent", 503
        ) from None


def monthly_usage_for_subject(
    sessions: sessionmaker[Session],
    reader: CoverageScheduleReader,
    subject: ExternalSubject,
    request_id: str,
    query: MonthlyUsageQuery,
) -> MonthlyUsageSummary:
    """Trusted composition fixes the reader/node ceiling; current grants are still required."""
    if reader.sessions.kw.get("bind") is not sessions.kw.get("bind"):
        raise ValueError("Monthly reading requires one configured database")
    query = MonthlyUsageQuery.model_validate(query.model_dump(mode="json"))
    subject = ExternalSubject.model_validate(subject.model_dump(mode="json"))
    deadline = monotonic() + 8
    count = calendar.monthrange(query.month.year, query.month.month)[1]
    try:
        with sessions() as db, db.no_autoflush:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            transaction_budget(db, 100, 1500, 7000)
            principal = reader.access.resolve_external_in_transaction(db, subject)
            if principal is None:
                raise DomainError("PERMISSION_DENIED", "Current identity is unavailable", 403)
            user_id = principal.user_id
            actor = ActorContext(actor_id=user_id, request_id=request_id)
            if query.mode == "node":
                require_saved_node_access(reader, db, actor, query.node_id)
            read_at = reader.clock()
            selected = selected_saved_days(
                reader,
                db,
                actor,
                query.node_id,
                tuple(query.month + timedelta(days=i) for i in range(count)),
                mode=query.mode,
                include_owner_usage=False,
            )
            zones = {row.timezone for row in selected if row.timezone is not None}
            if len(zones) != 1:
                raise DomainError(
                    "CONFLICT", "Monthly daily calendars differ or are unavailable", 409
                )
            timezone = zones.pop()
            today = read_at.astimezone(ZoneInfo(timezone)).date()
            days = tuple(monthly_day_value(row, today) for row in selected)
            saved = tuple(row for row in days if row.state == "saved")
            recorded = sum(row.recorded_microseconds or 0 for row in saved) if saved else None
            gaps = (
                sum(row.retained_gap_microseconds or 0 for row in saved)
                if saved and all(row.retained_gap_microseconds is not None for row in saved)
                else None
            )
            result = MonthlyUsageSummary.model_construct(
                **query.model_dump(),
                timezone=timezone,
                read_at=read_at,
                days=days,
                saved_days=len(saved),
                recorded_microseconds=recorded,
                retained_gap_microseconds=gaps,
                session_microseconds=recorded + gaps
                if recorded is not None and gaps is not None
                else None,
                total_usage_microseconds=recorded
                if len(saved) == count and all(row.coverage == "complete" for row in saved)
                else None,
            )
            result = result.model_copy(update={"fingerprint": result.content_fingerprint()})
            result = MonthlyUsageSummary.model_validate(result.model_dump(mode="json"))
            if (
                query.expected_fingerprint is not None
                and query.expected_fingerprint != result.fingerprint
            ):
                raise DomainError("CONFLICT", "Monthly saved sources changed; query again", 409)
        _current_access(sessions, reader, subject, actor, query, deadline)
        return result
    except DBAPIError:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Saved monthly database is unavailable", 503
        ) from None
    except (ValueError, TypeError, RecursionError):
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Saved monthly sources are inconsistent", 503
        ) from None
