"""Typed immutable accounting-source closures and exact original-state checks."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.ledger_schemas import UsagePostingConfiguration
from aris.modules.lyra.method_closure_models import AccountingHandoffClosureRow
from aris.modules.lyra.method_closure_schemas import (
    MAX_METHOD_CLOSURE_BYTES,
    AccountingHandoffClosure,
)
from aris.modules.lyra.trace_consumer_schemas import UsageTracePosition, canonical_trace


def superseded_accounting_source() -> DomainError:
    return DomainError(
        "USAGE_SOURCE_SUPERSEDED", "Accounting source was sealed at its explicit handoff", 409
    )


class AccountingClosureRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, consumer_id: str) -> AccountingHandoffClosure | None:
        row = self.db.get(AccountingHandoffClosureRow, consumer_id, populate_existing=True)
        if row is None:
            return None
        try:
            if len(row.canonical_closure.encode()) > MAX_METHOD_CLOSURE_BYTES:
                raise ValueError("Closure exceeds its budget")
            value = AccountingHandoffClosure.model_validate_json(row.canonical_closure)
            handoff = value.successor.handoff
            assert handoff is not None
            if canonical_trace(value) != row.canonical_closure or (
                value.predecessor.trace.consumer_id,
                value.predecessor.trace.node_id,
                value.successor.trace.consumer_id,
                value.predecessor.fingerprint,
                value.predecessor.recording.fingerprint,
                value.successor.fingerprint,
                str(value.position.record_id),
                str(handoff.snapshot_id),
                str(value.superseded_stream.plan.request.id) if value.superseded_stream else None,
                handoff.cutover.seq,
                handoff.cutover.compute_observed_at,
                value.before,
                str(value.event_id),
                value.created_at,
                value.fingerprint,
            ) != (
                row.consumer_id,
                row.node_id,
                row.successor_consumer_id,
                row.predecessor_fingerprint,
                row.posting_fingerprint,
                row.successor_fingerprint,
                row.position_record_id,
                row.prefix_snapshot_id,
                row.stream_id,
                row.cutover_seq,
                utc(row.cutover_at),
                utc(row.closed_before),
                row.event_id,
                utc(row.created_at),
                row.fingerprint,
            ):
                raise ValueError("Closure metadata differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Accounting closure is inconsistent", 503
            ) from None

    def for_successor(self, fingerprint: str) -> AccountingHandoffClosure | None:
        id = self.db.scalar(
            select(AccountingHandoffClosureRow.consumer_id).where(
                AccountingHandoffClosureRow.successor_fingerprint == fingerprint
            )
        )
        return self.get(id) if id is not None else None

    @staticmethod
    def require_position(value: AccountingHandoffClosure, position: UsageTracePosition) -> None:
        if value.position != position:
            raise DomainError("CONFLICT", "Sealed accounting source position changed", 409)

    @staticmethod
    def require_successor_position(
        value: AccountingHandoffClosure, position: UsageTracePosition
    ) -> None:
        if (
            position.configuration != value.successor.trace
            or position.revision < value.successor_prefix.through_revision
            or position.after_seq < value.successor_prefix.last_seq
        ):
            raise DomainError("CONFLICT", "Sealed accounting successor position differs", 409)

    def require_active(self, consumer_id: str) -> None:
        if self.get(consumer_id) is not None:
            raise superseded_accounting_source()

    def require_posting_window(
        self, node_id: str, configuration: UsagePostingConfiguration, end_at: datetime
    ) -> None:
        ids = tuple(
            self.db.scalars(
                select(AccountingHandoffClosureRow.consumer_id)
                .where(
                    AccountingHandoffClosureRow.node_id == node_id,
                    AccountingHandoffClosureRow.posting_fingerprint == configuration.fingerprint,
                )
                .limit(17)
            )
        )
        if len(ids) > 16:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Accounting closure selection exceeds its budget", 503
            )
        for id in ids:
            value = self.get(id)
            assert value is not None and value.successor.handoff is not None
            if value.predecessor.recording != configuration:
                raise DomainError(
                    "CONFLICT", "Closed accounting posting configuration differs", 409
                )
            if end_at > value.successor.handoff.cutover.compute_observed_at:
                raise superseded_accounting_source()

    def append(self, value: AccountingHandoffClosure) -> None:
        value = AccountingHandoffClosure.model_validate(value.model_dump())
        handoff = value.successor.handoff
        assert handoff is not None
        self.db.add(
            AccountingHandoffClosureRow(
                consumer_id=value.predecessor.trace.consumer_id,
                node_id=value.predecessor.trace.node_id,
                successor_consumer_id=value.successor.trace.consumer_id,
                predecessor_fingerprint=value.predecessor.fingerprint,
                posting_fingerprint=value.predecessor.recording.fingerprint,
                successor_fingerprint=value.successor.fingerprint,
                position_record_id=str(value.position.record_id),
                prefix_snapshot_id=str(handoff.snapshot_id),
                stream_id=str(value.superseded_stream.plan.request.id)
                if value.superseded_stream
                else None,
                cutover_seq=handoff.cutover.seq,
                cutover_at=handoff.cutover.compute_observed_at,
                closed_before=value.before,
                event_id=str(value.event_id),
                created_at=value.created_at,
                fingerprint=value.fingerprint,
                canonical_closure=canonical_trace(value),
            )
        )
