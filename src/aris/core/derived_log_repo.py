"""Bounded Core metadata inventory and exact live publication/causation pins."""

from collections.abc import Iterator

from sqlalchemy import String, and_, bindparam, cast, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.derived_log_schemas import DerivedLogPolicy
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.log_expiry_repo import event_snapshot
from aris.core.notifications.service import (
    referenced_event_groups_in_transaction as notice_group_refs,
)
from aris.core.notifications.service import (
    referenced_event_ids_in_transaction as notice_refs,
)
from aris.core.progress_log_repo import audit_snapshot
from aris.core.progress_log_schemas import ProgressAuditSnapshot, ProgressLogScope
from aris.core.relay.schemas import EventEnvelope
from aris.core.relay.service import (
    referenced_event_groups_in_transaction as relay_group_refs,
)
from aris.core.relay.service import (
    referenced_event_ids_in_transaction as relay_refs,
)

MAX_PAIRS = 32768
MAX_BYTES = 64 * 1024 * 1024


class DerivedLogRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def inventory(
        self, scope: ProgressLogScope, policy: DerivedLogPolicy
    ) -> tuple[list[EventEnvelope], list[ProgressAuditSnapshot]]:
        e = DomainEvent
        condition = and_(
            e.event_type.in_(policy.types),
            e.event_version == 1,
            e.payload["node_id"].as_string() == scope.aggregate_id,
            e.recorded_at < scope.before,
            e.occurred_at < scope.before,
        )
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
        aggregate_ids = tuple(sorted({value.aggregate_id for value in events}))
        for audit_row in self._audit_rows(aggregate_ids, policy):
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

    def _audit_rows(
        self, aggregate_ids: tuple[str, ...], policy: DerivedLogPolicy
    ) -> Iterator[AuditEntry]:
        # The event page above was completely validated and bounded. Reuse its
        # exact target set instead of scanning the event JSON a second time.
        if not aggregate_ids:
            return
        postgres = self.db.get_bind().dialect.name == "postgresql"
        pages = (
            (aggregate_ids,)
            if postgres
            else (aggregate_ids[index : index + 512] for index in range(0, len(aggregate_ids), 512))
        )
        for page in pages:
            if postgres:
                # A set-producing subquery keeps custom AND generic prepared
                # plans hashable. ANY(array_param) may scan every element per
                # audit row in a generic plan. One array also avoids bind limits.
                values = bindparam("aggregate_ids", value=list(page), type_=ARRAY(String(128)))
                targets = select(func.unnest(cast(values, ARRAY(String(128)))))
                target = AuditEntry.target.in_(targets)
            else:
                target = AuditEntry.target.in_(page)
            yield from self.db.scalars(
                select(AuditEntry)
                .where(AuditEntry.action.in_(policy.types), target)
                .limit(MAX_PAIRS * 2 + 1)
                .execution_options(yield_per=256)
            )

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


class ChildLogRepository:
    """Core-owned bounded metadata reads; concrete parent/version meaning is external."""

    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _anchor_scope(scope: ProgressLogScope) -> ColumnElement[bool]:
        e = DomainEvent
        return and_(
            e.payload["node_id"].as_string() == scope.aggregate_id,
            e.occurred_at < scope.before,
            e.recorded_at < scope.before,
        )

    def anchor_values(
        self, scope: ProgressLogScope, event_type: str, field: str
    ) -> tuple[str, ...]:
        e = DomainEvent
        values = tuple(
            self.db.scalars(
                select(e.payload[field].as_string())
                .where(e.event_type == event_type, self._anchor_scope(scope))
                .distinct()
                .limit(MAX_PAIRS + 1)
            )
        )
        if len(values) > MAX_PAIRS:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Anchor selector is bounded", 503)
        return tuple(v for v in values if isinstance(v, str) and len(v) <= 128)

    def present_targets(self, types: tuple[str, ...], ids: tuple[str, ...]) -> set[str]:
        if not ids or not types:
            return set()
        if len(ids) > MAX_PAIRS or len(types) > 12:
            raise ValueError("Parent selector exceeds its bounds")
        e = DomainEvent
        return set(
            self.db.scalars(
                select(e.aggregate_id)
                .where(e.event_type.in_(types), e.aggregate_id.in_(ids))
                .distinct()
            )
        )

    def inventory(
        self,
        scope: ProgressLogScope,
        types: tuple[str, ...],
        ids: tuple[str, ...] | None,
        *,
        anchor_filter: tuple[str, tuple[str, ...]] | None = None,
    ) -> tuple[list[EventEnvelope], list[ProgressAuditSnapshot]]:
        e, a = DomainEvent, AuditEntry
        if not types or len(types) > 12 or (ids is not None and len(ids) > MAX_PAIRS):
            raise ValueError("Normal parent inventory exceeds explicit selector bounds")
        condition: ColumnElement[bool] = e.event_type.in_(types)
        if ids is None:
            condition = and_(condition, self._anchor_scope(scope))
            if anchor_filter is not None:
                field, selected = anchor_filter
                if len(selected) > MAX_PAIRS:
                    raise ValueError("Anchor selector exceeds its bounds")
                # Include all matching events for each target, even conflicting
                # originals with a different selector value.
                targets_for_page = select(e.aggregate_id).where(
                    condition, e.payload[field].as_string().in_(selected)
                )
                condition = and_(condition, e.aggregate_id.in_(targets_for_page))
        else:
            condition = and_(condition, e.aggregate_id.in_(ids))
        events: list[EventEnvelope] = []
        audits: list[ProgressAuditSnapshot] = []
        size = 0
        for row in self.db.scalars(select(e).where(condition).limit(MAX_PAIRS + 1)):
            fact = event_snapshot(row)
            size += len(fact.model_dump_json().encode())
            if len(events) >= MAX_PAIRS or size > MAX_BYTES:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE", "Normal parent inventory is bounded", 503
                )
            events.append(fact)
        aggregates = tuple(sorted({e.aggregate_id for e in events}))
        if self.db.get_bind().dialect.name == "postgresql":
            # Keep the exact validated event target set hashable under both
            # custom and generic prepared plans, as for derived log inventory.
            values = bindparam(
                "child_aggregate_ids", value=list(aggregates), type_=ARRAY(String(128))
            )
            targets = select(func.unnest(cast(values, ARRAY(String(128)))))
            audit_targets = a.target.in_(targets)
        else:
            audit_targets = a.target.in_(aggregates)
        for audit_row in self.db.scalars(
            select(a).where(a.action.in_(types), audit_targets).limit(MAX_PAIRS + 1)
        ):
            audit_fact = audit_snapshot(audit_row)
            size += len(audit_fact.model_dump_json().encode())
            if len(audits) >= MAX_PAIRS or size > MAX_BYTES:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE", "Normal parent audit inventory is bounded", 503
                )
            audits.append(audit_fact)
        return events, audits

    def removable(self, primary: tuple[str, ...], facts: tuple[str, ...]) -> set[str]:
        if not 1 <= len(primary) <= 32 or not facts or len(facts) > 8192:
            raise ValueError("Normal child removal requires a bounded exact parent set")
        unpublished = set(
            self.db.scalars(
                select(OutboxEntry.event_id).where(
                    OutboxEntry.event_id.in_(facts), OutboxEntry.published_at.is_(None)
                )
            )
        )
        # Parent rows and their references stay intact. The existing one-query
        # unpublished-parent guard remains conservative; actual disposal/FK
        # reference ownership is about the <=32 children we will remove.
        blocked = relay_refs(self.db, primary) | notice_refs(self.db, primary)
        if unpublished != set(facts) or blocked:
            return set()
        causes = set(
            self.db.scalars(
                select(DomainEvent.causation_id).where(DomainEvent.causation_id.in_(primary))
            )
        )
        return set(primary) - causes


class ClosedLogRepository:
    """Exact whole-group reads and incoming references, including internal causation."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def inventory(
        self, types: tuple[str, ...], ids: tuple[str, ...]
    ) -> tuple[list[EventEnvelope], list[ProgressAuditSnapshot]]:
        if not types or len(types) > 12 or not 1 <= len(ids) <= 4096:
            raise ValueError("Closed group inventory exceeds its explicit bounds")
        events = list(
            self.db.scalars(
                select(DomainEvent)
                .where(DomainEvent.event_type.in_(types), DomainEvent.aggregate_id.in_(ids))
                .limit(4097)
            )
        )
        if len(events) > 4096:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Closed group event inventory is bounded", 503
            )
        if self.db.get_bind().dialect.name == "postgresql":
            values = bindparam("closed_ids", value=list(ids), type_=ARRAY(String(128)))
            targets = select(func.unnest(cast(values, ARRAY(String(128)))))
            condition = AuditEntry.target.in_(targets)
        else:
            condition = AuditEntry.target.in_(ids)
        audits = list(
            self.db.scalars(
                select(AuditEntry).where(AuditEntry.action.in_(types), condition).limit(4097)
            )
        )
        if len(audits) > 4096:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Closed group audit inventory is bounded", 503
            )
        event_facts, audit_facts = (
            [event_snapshot(e) for e in events],
            [audit_snapshot(a) for a in audits],
        )
        if sum(len(f.model_dump_json().encode()) for f in (*event_facts, *audit_facts)) > MAX_BYTES:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Closed group byte inventory is bounded", 503
            )
        return event_facts, audit_facts

    def unreferenced(self, ids: tuple[str, ...]) -> bool:
        if not 1 <= len(ids) <= 4096 or len(set(ids)) != len(ids):
            raise ValueError("Closed groups require one to4096 distinct original events")
        unpublished = set(
            self.db.scalars(
                select(OutboxEntry.event_id).where(
                    OutboxEntry.event_id.in_(ids), OutboxEntry.published_at.is_(None)
                )
            )
        )
        pages = tuple(ids[offset : offset + 256] for offset in range(0, len(ids), 256))
        if (
            unpublished != set(ids)
            or relay_group_refs(self.db, pages)
            or notice_group_refs(self.db, pages)
        ):
            return False
        return (
            self.db.scalar(
                select(DomainEvent.event_id)
                .where(DomainEvent.causation_id.in_(ids), DomainEvent.event_id.not_in(ids))
                .limit(1)
            )
            is None
        )
