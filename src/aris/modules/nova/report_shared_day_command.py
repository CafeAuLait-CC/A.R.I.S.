"""Confirm one reviewed source range from a closed report without publishing a revision."""

from datetime import timedelta

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.modules.lyra.shared_day_seal import SharedDaySealRequest, SharedDaySealService
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import (
    CORRECT_REPORTS_PERMISSION,
    SealReportSharedDay,
)
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.shared_day_source_locator import SharedDaySourceLocator
from aris.modules.vega.archive_guard_service import lock_archive_retirement_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class SealReportSharedDayCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="usage.seal_shared_day",
        required_permission=CORRECT_REPORTS_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, work: ReportCorrectionWorkService) -> None:
        work.require_writer()
        self.work = work
        self.locator = SharedDaySourceLocator(work.sources)
        self.seals = SharedDaySealService(work.sessions, clock=work.sources.clock)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return SealReportSharedDay.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        plan = self.work.sources.definition(SealReportSharedDay.model_validate(parameters).plan_id)
        return AccessScope(type="node", id=plan.calendar.scope.id)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        query = SealReportSharedDay.model_validate(parameters)
        plan = self.work.sources.definition(query.plan_id)
        node = plan.calendar.scope.id
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Shared day actor differs", 403)
        transaction_budget(session, 1000, 3000, 30000)
        with transaction_savepoint(session):
            self.work._execution(session, execution, node)
            # Use the same lock order as publication and retirement. A selection
            # or raw-source change must not pass between the final review and save.
            lock_archive_retirement_in_transaction(
                session,
                UsageArchiveHeadQuery(agent_id=plan.configuration.trace.agent_id, node_id=node),
            )
            ReportPublicationRepository(session).lock(query.original.id)
            offered = self.locator.locate_in_transaction(
                session, execution, query.plan_id, query.original, query.selected, query.day
            )
            source = next(
                (
                    item.request
                    for item in offered
                    if (item.request.first_seq, item.request.last_seq)
                    == (query.first_seq, query.last_seq)
                ),
                None,
            )
            if source is None:
                raise DomainError(
                    "CONFLICT", "The reviewed shared range is no longer available", 409
                )

            def source_saved() -> None:
                if self.work.sources.source_changed is not None:
                    week = query.day - timedelta(days=query.day.weekday())
                    self.work.sources.source_changed(
                        session, plan, week, query.original.fingerprint, "seal"
                    )

            saved = self.seals.seal_in_transaction(
                session,
                execution,
                SharedDaySealRequest(
                    source=source, expected_evidence_fingerprint=query.expected_evidence_fingerprint
                ),
                on_created=source_saved,
            )
            self.work._execution(session, execution, node)
            return {
                "day": str(query.day),
                "cell_count": len(saved.evidence.original_cells),
                "evidence_fingerprint": saved.evidence.fingerprint,
                "published": False,
            }
