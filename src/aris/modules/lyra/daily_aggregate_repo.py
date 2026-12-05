"""Read explicitly retired day aggregates without opening interval or ledger data."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.daily_aggregate_models import DailyAggregateRetirementRow
from aris.modules.lyra.daily_aggregate_schemas import (
    DailyAggregateRetirement,
    DailyAggregateSuccessor,
    aggregate_marker,
)
from aris.modules.lyra.daily_rollup_models import DailyUsageRollupRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


class DailyAggregateRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, node_id: str, ids: tuple[UUID, ...]) -> dict[UUID, DailyAggregateSuccessor]:
        return {id: value for id, (value, _) in self.get_with_receipts(node_id, ids).items()}

    def get_with_receipts(
        self, node_id: str, ids: tuple[UUID, ...]
    ) -> dict[UUID, tuple[DailyAggregateSuccessor, DailyAggregateRetirement]]:
        r, original = DailyAggregateRetirementRow, DailyUsageRollupRow
        records = self.db.execute(
            select(r, original)
            .join(original, original.snapshot_id == r.snapshot_id)
            .where(original.node_id == node_id, r.snapshot_id.in_(tuple(str(id) for id in ids)))
        )
        values = {}
        try:
            for row, source in records:
                if (
                    len(row.canonical_aggregate.encode()) > 262144
                    or len(row.canonical_receipt.encode()) > 4096
                ):
                    raise ValueError("Oversized daily aggregate source")
                aggregate = DailyAggregateSuccessor.model_validate_json(row.canonical_aggregate)
                receipt = DailyAggregateRetirement.model_validate_json(row.canonical_receipt)
                if (
                    canonical_trace(aggregate) != row.canonical_aggregate
                    or canonical_trace(receipt) != row.canonical_receipt
                    or aggregate_marker(receipt) != row.canonical_tombstone
                    or source.canonical_rollup != row.canonical_tombstone
                    or source.fingerprint != receipt.source_summary_fingerprint
                    or source.snapshot_fingerprint != receipt.snapshot_fingerprint
                    or aggregate.query.node_id != node_id
                    or aggregate.source_summary_fingerprint != receipt.source_summary_fingerprint
                    or aggregate.snapshot_fingerprint != receipt.snapshot_fingerprint
                    or aggregate.fingerprint != receipt.aggregate_fingerprint
                    or receipt.aggregate_body_bytes != len(row.canonical_aggregate.encode())
                    or (
                        str(aggregate.snapshot_id),
                        str(receipt.snapshot_id),
                        str(receipt.work_id),
                        receipt.source_summary_fingerprint,
                        receipt.aggregate_fingerprint,
                        receipt.fingerprint,
                        receipt.original_body_bytes,
                        receipt.retired_at,
                    )
                    != (
                        source.snapshot_id,
                        row.snapshot_id,
                        row.work_id,
                        row.source_summary_fingerprint,
                        row.aggregate_fingerprint,
                        row.fingerprint,
                        row.original_body_bytes,
                        utc(row.retired_at),
                    )
                ):
                    raise ValueError("Daily aggregate successor or original binding differs")
                values[aggregate.snapshot_id] = aggregate, receipt
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "CONFLICT", "Stored daily aggregate successor is inconsistent", 409
            ) from None
        return values

    def append(self, value: DailyAggregateSuccessor, receipt: DailyAggregateRetirement) -> None:
        self.db.add(
            DailyAggregateRetirementRow(
                snapshot_id=str(value.snapshot_id),
                work_id=str(receipt.work_id),
                source_summary_fingerprint=receipt.source_summary_fingerprint,
                aggregate_fingerprint=value.fingerprint,
                fingerprint=receipt.fingerprint,
                original_body_bytes=receipt.original_body_bytes,
                retired_at=receipt.retired_at,
                canonical_aggregate=canonical_trace(value),
                canonical_receipt=canonical_trace(receipt),
                canonical_tombstone=aggregate_marker(receipt),
            )
        )
        self.db.flush()
