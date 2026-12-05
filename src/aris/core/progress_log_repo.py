"""Two bounded metadata scans per newly completed scope; writes remain Core-owned."""

from typing import Any

from sqlalchemy import String, and_, cast, exists, or_, select
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.log_expiry_repo import event_snapshot
from aris.core.notifications.models import NotificationOutbox
from aris.core.progress_log_schemas import (
    ProgressAuditSnapshot,
    ProgressLogPolicy,
    ProgressLogScope,
)
from aris.core.relay.models import ConsumerInbox, EventPublication
from aris.core.relay.schemas import EventEnvelope
from aris.core.time import utc

MAX_GROUPS = 32768
MAX_BYTES = 64 * 1024 * 1024


def audit_snapshot(row: AuditEntry) -> ProgressAuditSnapshot:
    return ProgressAuditSnapshot(
        **{c: getattr(row, c) for c in ProgressAuditSnapshot.model_fields if c != "recorded_at"},
        recorded_at=utc(row.recorded_at),
    )


def primary_condition(scope: ProgressLogScope, policy: ProgressLogPolicy) -> Any:
    e = DomainEvent
    return and_(
        e.event_type == policy.primary_type,
        e.event_version == 1,
        e.aggregate_type == policy.primary_aggregate,
        e.aggregate_id == scope.aggregate_id,
        e.aggregate_version <= scope.through_version,
        e.recorded_at < scope.before,
        e.occurred_at < scope.before,
    )


class ProgressLogRepository:
    def __init__(self, db: Session, policy: ProgressLogPolicy) -> None:
        self.db, self.policy = db, policy

    def inventory(
        self, scope: ProgressLogScope
    ) -> tuple[list[EventEnvelope], list[ProgressAuditSnapshot]]:
        e, a, p = DomainEvent, AuditEntry, self.policy
        primary = primary_condition(scope, p)
        jobs = select(e.causation_id).where(primary)
        entry_ids = select(cast(e.payload["entry_id"].as_string(), String)).where(primary)
        events = self.db.scalars(
            select(e)
            .where(
                or_(primary, and_(e.aggregate_type == p.job_aggregate, e.aggregate_id.in_(jobs)))
            )
            .limit(MAX_GROUPS * 5 + 1)
            .execution_options(yield_per=256)
        )
        values: list[EventEnvelope] = []
        audits: list[ProgressAuditSnapshot] = []
        size = 0
        for row in events:
            value = event_snapshot(row)
            size += len(value.model_dump_json().encode())
            if len(values) >= MAX_GROUPS * 5 or size > MAX_BYTES:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE", "Progress inventory exceeds its finite budget", 503
                )
            values.append(value)
        statement = (
            select(a)
            .where(
                or_(
                    and_(a.action == p.primary_type, a.target.in_(entry_ids)),
                    and_(a.action.in_(p.types[1:]), a.target.in_(jobs)),
                )
            )
            .limit(MAX_GROUPS * 5 + 1)
            .execution_options(yield_per=256)
        )
        for audit_row in self.db.scalars(statement):
            saved = audit_snapshot(audit_row)
            size += len(saved.model_dump_json().encode())
            if len(audits) >= MAX_GROUPS * 5 or size > MAX_BYTES:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE", "Progress inventory exceeds its finite budget", 503
                )
            audits.append(saved)
        return values, audits

    def removable(self, ids: tuple[str, ...]) -> set[str]:
        if not 1 <= len(ids) <= 256:
            raise ValueError("At most256 progress targets may be checked")
        return set(
            self.db.scalars(
                select(OutboxEntry.event_id).where(
                    OutboxEntry.event_id.in_(ids),
                    OutboxEntry.published_at.is_(None),
                    ~exists(
                        select(EventPublication.event_id).where(
                            EventPublication.event_id == OutboxEntry.event_id
                        )
                    ),
                    ~exists(
                        select(ConsumerInbox.event_id).where(
                            ConsumerInbox.event_id == OutboxEntry.event_id
                        )
                    ),
                    ~exists(
                        select(NotificationOutbox.id).where(
                            NotificationOutbox.event_id == OutboxEntry.event_id
                        )
                    ),
                )
            )
        )
