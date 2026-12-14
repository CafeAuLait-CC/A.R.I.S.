"""Configured report authority and public day-source reads for corrections."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequirement, AccessScope, AuthorizedUsersQuery
from aris.core.access.service import AccessService
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_stream_calendar import coverage_day_query
from aris.modules.lyra.retained_day_source import retained_day_sources_in_transaction
from aris.modules.lyra.retention_ledger_sources import changed_retention_days
from aris.modules.lyra.saved_day_sources import (
    SavedDaySourceQuery,
    SavedDaySourcesService,
    SavedDaySourceStatus,
)
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.coverage_schedule_schemas import (
    CoverageScheduleDefinition,
    DailyCoveragePeriodResult,
)
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import (
    CORRECT_REPORTS_PERMISSION,
    ReportLedgerChangeQuery,
    ReportLedgerChanges,
    ReportVersionReference,
    StoredReportPublication,
)
from aris.modules.vega.usage_archive_service import VegaUsageArchive

ReportSourceChange = Callable[
    [Session, CoverageScheduleDefinition, date, str, Literal["selection", "seal", "shared_review"]],
    None,
]


@dataclass(frozen=True)
class CorrectionSourceState:
    day: SavedDaySourceStatus
    arrivals: int

    @property
    def changed(self) -> bool:
        return bool(self.arrivals) or not self.day.ledger_check.anchor_unchanged


class ReportCorrectionSources:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        plans: tuple[CoverageScheduleDefinition, ...],
        *,
        clock: Callable[[], datetime] | None = None,
        source_changed: ReportSourceChange | None = None,
    ) -> None:
        if (
            not 1 <= len(plans) <= 8
            or len({plan.id for plan in plans}) != len(plans)
            or any(not plan.daily_rollups for plan in plans)
        ):
            raise ValueError("Report corrections require bounded explicit daily report calendars")
        self.sessions, self.namespace = sessions, namespace
        self.plans = {
            plan.id: CoverageScheduleDefinition.model_validate(plan.model_dump(mode="json"))
            for plan in plans
        }
        self.source_changed = source_changed
        self.clock = clock or (lambda: datetime.now(UTC))
        self.access = AccessService(sessions)
        self.days = SavedDaySourcesService(sessions, clock=self.clock)
        self.archive = VegaUsageArchive(sessions, clock=self.clock)

    def now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Report correction clock requires a timezone")
        return value.astimezone(UTC)

    def definition(self, id: UUID) -> CoverageScheduleDefinition:
        plan = self.plans.get(id)
        if plan is None:
            raise DomainError("NOT_FOUND", "Report calendar is not available for corrections", 404)
        return plan

    def require(self, db: Session, actor: ActorContext, node_id: str) -> None:
        actor = ActorContext(actor_id=actor.actor_id, request_id=actor.request_id)
        users = self.access.permitted_users_in_transaction(
            db,
            AuthorizedUsersQuery(
                user_ids=(actor.actor_id,),
                provider=self.namespace.provider,
                namespace=self.namespace.namespace,
                requirements=tuple(
                    AccessRequirement(permission=name, scope=AccessScope(type="node", id=node_id))
                    for name in (CORRECT_REPORTS_PERMISSION, "usage.read_all")
                ),
            ),
        )
        if not users:
            raise DomainError(
                "PERMISSION_DENIED", "Report correction permission is unavailable", 403
            )

    def original(
        self, db: Session, actor: ActorContext, plan_id: UUID, reference: ReportVersionReference
    ) -> tuple[CoverageScheduleDefinition, DailyCoveragePeriodResult]:
        plan = self.definition(plan_id)
        self.require(db, actor, plan.calendar.scope.id)
        repo = CoverageScheduleRepository(db)
        original = repo.daily_result(reference.id)
        if (
            original is None
            or original.schedule_id != plan.id
            or original.fingerprint != reference.fingerprint
        ):
            raise DomainError("NOT_FOUND", "Original weekly report is unavailable", 404)
        published = repo.published_daily_week(plan, original.week)
        if (
            published != original
            or original.report.end_at > self.now()
            or original.report.query.node_id != plan.calendar.scope.id
            or original.report.query.timezone != plan.calendar.timezone
        ):
            raise DomainError("CONFLICT", "Correction requires its exact closed weekly report", 409)
        return plan, original

    def current(
        self, db: Session, original: DailyCoveragePeriodResult
    ) -> StoredReportPublication | None:
        result = ReportPublicationRepository(db).current(original.id)
        if result is not None and (
            result.namespace != self.namespace
            or result.request.plan_id != original.schedule_id
            or result.request.original
            != ReportVersionReference(id=original.id, fingerprint=original.fingerprint)
            or result.definition_fingerprint != original.definition_fingerprint
            or result.week != original.week
            or result.report.query != original.report.query
            or result.published_at < original.created_at
            or result.published_at > self.now()
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Selected weekly report source is inconsistent", 503
            )
        return result

    def day_source(
        self,
        db: Session,
        actor: ActorContext,
        plan: CoverageScheduleDefinition,
        reference: WeeklySourceDay,
        *,
        freeze_ledger: bool = False,
    ) -> CorrectionSourceState:
        self.require(db, actor, plan.calendar.scope.id)
        day = self.days.read_in_transaction(
            db,
            actor,
            SavedDaySourceQuery(
                node_id=plan.calendar.scope.id,
                snapshot_id=reference.snapshot_id,
                expected_snapshot_fingerprint=reference.snapshot_fingerprint,
                include_session_context=plan.session_occupancy is True,
            ),
            freeze_ledger=freeze_ledger,
        )
        if day.header.configuration != plan.configuration:
            raise DomainError("CONFLICT", "Correction day uses a different reporting method", 409)
        (arrivals,) = self.archive.arrivals_outside_freezes_in_transaction(
            db, (day.archive_freeze,)
        )
        self.require(db, actor, plan.calendar.scope.id)
        return CorrectionSourceState(day=day, arrivals=arrivals)

    def ledger_changes_in_transaction(
        self, db: Session, actor: ActorContext, query: ReportLedgerChangeQuery
    ) -> ReportLedgerChanges:
        plan, original = self.original(db, actor, query.plan_id, query.original)
        current = self.current(db, original)
        selected = current.reference if current else query.original
        if selected != query.selected:
            raise DomainError("CONFLICT", "Selected report changed; reopen it before checking", 409)
        report = current.report if current else original.report
        node = plan.calendar.scope.id
        references = {
            day.snapshot_id: (
                coverage_day_query(node, day.day, plan.calendar.timezone),
                day.snapshot_fingerprint,
            )
            for day in report.days
        }
        if len(references) != len(report.days) or len({day.day for day in report.days}) != len(
            report.days
        ):
            raise DomainError("CONFLICT", "Selected reporting day identities differ", 409)
        sources = retained_day_sources_in_transaction(
            db, node, references, include_session_context=plan.session_occupancy is True
        )
        if set(sources) != set(references):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved reporting sources are incomplete", 503
            )
        days = {day.day: sources[day.snapshot_id] for day in report.days}
        changed = changed_retention_days(db, node, days)
        self.require(db, actor, node)
        latest = self.current(db, original)
        if (latest.reference if latest else query.original) != selected:
            raise DomainError("CONFLICT", "Selected report changed during the check", 409)
        return ReportLedgerChanges(
            node_id=node,
            selected=selected,
            checked_days=tuple(sorted(days)),
            changed_days=changed,
            read_at=self.now(),
        )

    def protect_rebuild(self, db: Session, state: CorrectionSourceState) -> None:
        header = state.day.header
        after = (
            header.prefix_checkpoint.last_seq
            if header.prefix_checkpoint
            else header.configuration.trace.initial_after_seq
        )
        self.archive.protect_source_in_transaction(db, header.source.query, after_seq=after)
