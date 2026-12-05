"""Bounded selection only; original operation and retained-source readers keep their authority."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, and_, cast, func, or_, select
from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.ledger_reuse_schemas import InspectLedgerOperationReuse
from aris.modules.lyra.models import UsageDerivation, UsageLedgerOperationRow


@dataclass(frozen=True)
class LedgerReuseCandidate:
    derivation_id: UUID
    operation_id: UUID
    as_of: datetime
    source_bytes: int


class LedgerReuseRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def candidates(self, query: InspectLedgerOperationReuse) -> tuple[LedgerReuseCandidate, ...]:
        cap, derivation, operation = (
            DerivationRetirementRow,
            UsageDerivation,
            UsageLedgerOperationRow,
        )
        scope = [cap.node_id == query.node_id]
        if query.after is not None:
            scope.append(
                or_(
                    derivation.as_of > query.after.as_of,
                    and_(
                        derivation.as_of == query.after.as_of,
                        cap.derivation_id > str(query.after.derivation_id),
                    ),
                )
            )

        def size(column: Any) -> Any:
            return (
                func.octet_length(column)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )

        statement = (
            select(
                cap.derivation_id,
                cap.operation_id,
                derivation.as_of,
                size(cap.canonical_receipt)
                + size(operation.canonical_request)
                + size(operation.canonical_result),
            )
            .select_from(cap)
            .join(derivation, derivation.id == cap.derivation_id)
            .join(operation, operation.id == cap.operation_id)
            .where(*scope)
            .order_by(derivation.as_of, cap.derivation_id)
            .limit(query.limit + 1)
        )
        return tuple(
            LedgerReuseCandidate(UUID(id), UUID(op), utc(as_of), size)
            for id, op, as_of, size in self.db.execute(statement)
        )
