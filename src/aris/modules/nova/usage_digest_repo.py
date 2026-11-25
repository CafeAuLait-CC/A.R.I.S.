"""Nova owns a small delivery-request event; Core owns its notification attempts."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.nova.usage_digest_schemas import WeeklyDigestSummary


class WeeklyDigestRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def event(self, id: str) -> DomainEvent | None:
        return self.session.get(DomainEvent, id, populate_existing=True)

    def request_event(self, summary: WeeklyDigestSummary, event: DomainEvent) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            self.session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(summary.selection.event_id.bytes[:8], signed=True)},
            )
        existing = self.session.get(DomainEvent, str(summary.selection.event_id))
        if existing is not None:
            if (
                existing.event_type != event.event_type
                or existing.event_version != 1
                or existing.aggregate_version != 1
                or existing.causation_id != event.causation_id
                or existing.aggregate_type != event.aggregate_type
                or existing.aggregate_id != event.aggregate_id
                or existing.payload != event.payload
            ):
                raise DomainError("CONFLICT", "Saved digest request has different content", 409)
            return
        self.session.add(event)
        self.session.flush()
        # NotificationOutbox is the only delivery handoff for this request.
        # There are no relay consumers or a second generic publication job.
