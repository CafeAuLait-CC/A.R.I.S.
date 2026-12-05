"""Retired operation bodies reuse exact existing source receipts, then normal ledger checks."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.ledger_operation_provenance import original_operation_from_retirement
from aris.modules.lyra.ledger_schemas import (
    StoredUsageOperation,
    canonical_ledger,
    ledger_fingerprint,
)
from aris.modules.lyra.models import UsageLedgerOperationRow
from aris.modules.lyra.operation_retirement_models import LedgerOperationRetirementRow
from aris.modules.lyra.operation_retirement_schemas import (
    LedgerOperationRetirement,
    operation_tombstone,
)


@dataclass(frozen=True)
class RetiredLedgerOperation:
    retirement: LedgerOperationRetirement
    original: StoredUsageOperation


class LedgerOperationRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, RetiredLedgerOperation]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Retired operation reads require at most 128 unique IDs")
        if not ids:
            return {}
        r, o = LedgerOperationRetirementRow, UsageLedgerOperationRow
        rows = self.db.execute(
            select(r, *o.__table__.c)
            .join(o, o.id == r.operation_id)
            .where(r.operation_id.in_(tuple(str(id) for id in ids)))
        ).all()
        caps = DerivationRetirementRepository(self.db).get_many(
            tuple(UUID(row[0].derivation_id) for row in rows)
        )
        result = {}
        try:
            for row in rows:
                saved, metadata = row[0], row._mapping
                value = LedgerOperationRetirement(
                    operation_id=UUID(saved.operation_id),
                    work_id=UUID(saved.work_id),
                    derivation_id=UUID(saved.derivation_id),
                    derivation_retirement_fingerprint=saved.derivation_retirement_fingerprint,
                    retired_at=utc(saved.retired_at),
                    original_request_bytes=saved.original_request_bytes,
                    original_result_bytes=saved.original_result_bytes,
                    fingerprint=saved.fingerprint,
                )
                cap = caps.get(value.derivation_id)
                if cap is None:
                    raise ValueError("Missing original success")
                original = original_operation_from_retirement(cap)
                request, receipt = (
                    canonical_ledger(original.request),
                    canonical_ledger(original.receipt),
                )
                if (
                    value.work_id != cap.work_id
                    or value.derivation_retirement_fingerprint != cap.fingerprint
                    or value.operation_id != cap.recording.id
                    or value.retired_at < cap.retired_at
                    or len(request.encode()) != value.original_request_bytes
                    or len(receipt.encode()) != value.original_result_bytes
                    or operation_tombstone(value) != saved.canonical_tombstone
                    or (
                        saved.operation_id,
                        original.receipt.request_fingerprint,
                        ledger_fingerprint("result", receipt),
                        original.receipt.created_at,
                        "null",
                        saved.canonical_tombstone,
                    )
                    != (
                        metadata["id"],
                        metadata["request_fingerprint"],
                        metadata["result_fingerprint"],
                        utc(metadata["created_at"]),
                        metadata["canonical_request"],
                        metadata["canonical_result"],
                    )
                ):
                    raise ValueError("Retired operation differs from its original success")
                result[value.operation_id] = RetiredLedgerOperation(value, original)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Retired ledger operation is inconsistent", 503
            ) from None
        return result

    def append_many(self, values: tuple[LedgerOperationRetirement, ...]) -> None:
        if not 1 <= len(values) <= 16 or len({value.operation_id for value in values}) != len(
            values
        ):
            raise ValueError("Retirement writes require one to sixteen unique operations")
        self.db.add_all(
            [
                LedgerOperationRetirementRow(
                    operation_id=str(value.operation_id),
                    work_id=str(value.work_id),
                    derivation_id=str(value.derivation_id),
                    derivation_retirement_fingerprint=value.derivation_retirement_fingerprint,
                    fingerprint=value.fingerprint,
                    retired_at=value.retired_at,
                    original_request_bytes=value.original_request_bytes,
                    original_result_bytes=value.original_result_bytes,
                    canonical_tombstone=operation_tombstone(value),
                )
                for value in values
            ]
        )
        self.db.flush()
        saved = self.get_many(tuple(value.operation_id for value in values))
        if {id: item.retirement for id, item in saved.items()} != {
            value.operation_id: value for value in values
        }:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Retired ledger operations were not saved", 503
            )
