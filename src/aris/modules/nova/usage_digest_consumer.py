"""A committed weekly report creates scoped delivery intents in the relay transaction."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.relay.schemas import ConsumerDefinition, EventEnvelope, EventSelector
from aris.core.relay.service import DatabaseEventConsumer, fingerprint
from aris.core.time import utc
from aris.modules.nova.coverage_schedule_repo import CoverageScheduleRepository
from aris.modules.nova.usage_digest_schemas import EnqueueWeeklyDigest, WeeklyDigestSelection
from aris.modules.nova.usage_digest_service import WeeklyDigestService

WEEKLY_DIGEST_EVENT = EventSelector(
    event_type="weekly_coverage.daily_report_saved", event_version=1
)


class WeeklyDigestConsumer(DatabaseEventConsumer):
    def __init__(
        self,
        service: WeeklyDigestService,
        operator_user_id: UUID,
        recipient_user_id: UUID,
        mode: Literal["mine", "node"],
        node_ids: tuple[str, ...],
        after: datetime,
        *,
        channel_id: str | None = None,
    ) -> None:
        if service.weeks is None or not service.weeks.plan_ids:
            raise ValueError("automatic weekly delivery requires configured saved-report plans")
        self.service, self.operator_user_id = service, operator_user_id
        self.recipient_user_id, self.mode, self.node_ids = recipient_user_id, mode, node_ids
        self.after = utc(after)
        self.channel_id = channel_id
        if channel_id != service.channel_id or (channel_id is not None and mode != "node"):
            raise ValueError("Weekly consumer destination differs from its service")
        self.definition = ConsumerDefinition(
            consumer_id=("nova.weekly_channel_digest." + fingerprint(channel_id))
            if channel_id is not None
            else "nova.weekly_digest." + str(recipient_user_id),
            revision=fingerprint(
                {
                    "operator": str(operator_user_id),
                    "recipient": str(recipient_user_id),
                    "mode": mode,
                    "nodes": node_ids,
                    "plans": sorted(str(id) for id in service.weeks.plan_ids),
                    "after": self.after.isoformat(),
                    **({"channel": channel_id} if channel_id is not None else {}),
                }
            ),
            events=(WEEKLY_DIGEST_EVENT,),
        )

    def consume(self, session: Session, envelope: EventEnvelope) -> None:
        if envelope.recorded_at < self.after:
            return
        assert self.service.weeks is not None
        try:
            plan_id = UUID(envelope.aggregate_id)
        except ValueError:
            raise DomainError("EVENT_INVALID", "Weekly event plan is invalid", 422) from None
        if plan_id not in self.service.weeks.plan_ids:
            return
        repo = CoverageScheduleRepository(session)
        status = repo.get(plan_id)
        if status is None:
            raise DomainError("CONFLICT", "Weekly plan is missing", 409)
        node = status.definition.calendar.scope.id
        if node not in self.node_ids:
            return
        try:
            result_id = UUID(str(envelope.payload["result_id"]))
        except (ValueError, KeyError):
            raise DomainError("EVENT_INVALID", "Weekly event result is invalid", 422) from None
        saved = repo.daily_result(result_id)
        if (
            saved is None
            or saved.event_id != envelope.event_id
            or saved.schedule_id != plan_id
            or saved.definition_fingerprint != status.definition.fingerprint
            or envelope.aggregate_type != "weekly_coverage_schedule"
            or envelope.causation_id != plan_id
            or envelope.payload.get("schedule_id") != str(plan_id)
            or envelope.payload.get("definition_fingerprint") != saved.definition_fingerprint
            or envelope.payload.get("report_fingerprint") != saved.report.fingerprint
            or envelope.payload.get("coverage") != saved.report.coverage
        ):
            raise DomainError("CONFLICT", "Weekly event differs from its saved report", 409)
        selection = WeeklyDigestSelection(
            source="daily_rollups",
            id=saved.id,
            node_id=node,
            week=saved.week,
            timezone=saved.report.query.timezone,
            mode=self.mode,
            recipient_user_id=self.recipient_user_id,
            channel_id=self.channel_id,
        )
        actor = ActorContext(actor_id=self.operator_user_id, request_id=str(envelope.event_id))
        summary = self.service.preview_in_transaction(session, actor, selection)
        self.service.enqueue_in_transaction(
            session,
            actor,
            EnqueueWeeklyDigest(
                selection=selection, expected_summary_fingerprint=summary.fingerprint
            ),
        )
