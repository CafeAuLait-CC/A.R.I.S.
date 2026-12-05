"""Bounded Core metadata inventory and exact live publication/causation pins."""

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.derived_log_schemas import DerivedLogPolicy
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.log_expiry_repo import event_snapshot
from aris.core.notifications.service import referenced_event_ids_in_transaction as notice_refs
from aris.core.progress_log_repo import audit_snapshot
from aris.core.progress_log_schemas import ProgressAuditSnapshot, ProgressLogScope
from aris.core.relay.schemas import EventEnvelope
from aris.core.relay.service import referenced_event_ids_in_transaction as relay_refs

MAX_PAIRS = 32768
MAX_BYTES = 64 * 1024 * 1024


class DerivedLogRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def inventory(
        self, scope: ProgressLogScope, policy: DerivedLogPolicy
    ) -> tuple[list[EventEnvelope], list[ProgressAuditSnapshot]]:
        e, a = DomainEvent, AuditEntry
        condition = and_(
            e.event_type.in_(policy.types),
            e.event_version == 1,
            e.payload["node_id"].as_string() == scope.aggregate_id,
            e.recorded_at < scope.before,
            e.occurred_at < scope.before,
        )
        objects = select(e.aggregate_id).where(condition)
        events: list[EventEnvelope] = []
        audits: list[ProgressAuditSnapshot] = []
        size = 0
        for row in self.db.scalars(
            select(e).where(condition).limit(MAX_PAIRS * 2 + 1).execution_options(yield_per=256)
        ):
            value = event_snapshot(row)
            size += len(value.model_dump_json().encode())
            if len(events) >= MAX_PAIRS * 2 or size > MAX_BYTES:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE", "Derived log inventory exceeds its finite budget", 503
                )
            events.append(value)
        for audit_row in self.db.scalars(
            select(a)
            .where(a.action.in_(policy.types), a.target.in_(objects))
            .limit(MAX_PAIRS * 2 + 1)
            .execution_options(yield_per=256)
        ):
            saved = audit_snapshot(audit_row)
            size += len(saved.model_dump_json().encode())
            if len(audits) >= MAX_PAIRS * 2 or size > MAX_BYTES:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE",
                    "Derived audit inventory exceeds its finite budget",
                    503,
                )
            audits.append(saved)
        return events, audits

    def removable(self, primary: tuple[str, ...], anchors: tuple[str, ...]) -> set[str]:
        if not 1 <= len(primary) <= 64 or len(primary) != len(anchors):
            raise ValueError("Derived logs require one to64 exact source pairs")
        ids = tuple(sorted(set(primary + anchors)))
        unpublished = set(
            self.db.scalars(
                select(OutboxEntry.event_id).where(
                    OutboxEntry.event_id.in_(ids), OutboxEntry.published_at.is_(None)
                )
            )
        )
        blocked = relay_refs(self.db, ids) | notice_refs(self.db, ids)
        # Causation is a real semantic reference even when it is not an FK.
        causes = set(
            self.db.scalars(
                select(DomainEvent.causation_id).where(DomainEvent.causation_id.in_(primary))
            )
        )
        return {
            p
            for p, a in zip(primary, anchors, strict=True)
            if p in unpublished
            and a in unpublished
            and p not in blocked
            and a not in blocked
            and p not in causes
        }
