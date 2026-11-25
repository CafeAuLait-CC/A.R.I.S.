"""Small deterministic notice requests; ordinary success reports create none."""

from datetime import datetime
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.core.time import utc
from aris.modules.lyra.reporting_notice_schemas import ReportingNotice

EVENT_TYPE = "lyra.reporting.notice_requested"


class ReportingNoticeRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, id: UUID, operator_id: UUID) -> ReportingNotice | None:
        row = self.session.get(DomainEvent, str(id))
        if row is None:
            return None
        try:
            notice = ReportingNotice.model_validate(row.payload["notice"])
            if (
                row.event_id != str(notice.event_id)
                or row.event_type != EVENT_TYPE
                or row.event_version != 1
                or row.aggregate_type != "reporting_notice"
                or row.aggregate_id != notice.source.node_id
                or row.aggregate_version != (notice.source_seq or 1)
                or utc(row.occurred_at) != notice.occurred_at
                or row.causation_id != str(notice.event_id)
                or row.actor != str(operator_id)
                or row.payload.get("fingerprint") != notice.fingerprint
            ):
                raise ValueError("Notice request metadata differs")
            return notice
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "NOTIFICATION_CHANGED", "Stored reception notice differs", 409
            ) from None

    def ensure(self, notice: ReportingNotice, operator_id: UUID, now: datetime) -> None:
        insert = (
            pg_insert if self.session.get_bind().dialect.name == "postgresql" else sqlite_insert
        )
        self.session.execute(
            insert(DomainEvent)
            .values(
                event_id=str(notice.event_id),
                event_type=EVENT_TYPE,
                event_version=1,
                aggregate_type="reporting_notice",
                aggregate_id=notice.source.node_id,
                aggregate_version=notice.source_seq or 1,
                actor=str(operator_id),
                occurred_at=notice.occurred_at,
                recorded_at=now,
                correlation_id="reporting-notice-" + str(notice.event_id),
                causation_id=str(notice.event_id),
                payload={
                    "notice": notice.model_dump(mode="json"),
                    "fingerprint": notice.fingerprint,
                },
            )
            .on_conflict_do_nothing(index_elements=[DomainEvent.event_id])
        )
        if self.get(notice.event_id, operator_id) != notice:
            raise DomainError("CONFLICT", "Reception notice content differs", 409)
