"""Bound candidate metadata before loading any original ledger or retained source body."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.ledger_entry_reuse_schemas import InspectLedgerEntryReuse
from aris.modules.lyra.models import UsageLedgerEntryRow


@dataclass(frozen=True)
class LedgerEntryReuseCandidate:
    entry_id: UUID
    derivation_id: UUID
    revision: int
    source_bytes: int


class LedgerEntryReuseRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def candidates(self, query: InspectLedgerEntryReuse) -> tuple[LedgerEntryReuseCandidate, ...]:
        cap, entry = DerivationRetirementRow, UsageLedgerEntryRow
        original_fingerprint = (
            cast(cap.canonical_receipt, JSONB)["entry_fingerprint"].astext
            if self.db.get_bind().dialect.name == "postgresql"
            else func.json_extract(cap.canonical_receipt, "$.entry_fingerprint")
        )
        scope = [entry.node_id == query.node_id, entry.kind == "measurement"]
        if query.after_revision is not None:
            scope.append(entry.revision > query.after_revision)

        def size(column: Any) -> Any:
            return (
                func.octet_length(column)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )

        statement = (
            select(
                entry.id,
                cap.derivation_id,
                entry.revision,
                size(cap.canonical_receipt) + size(entry.canonical_entry),
            )
            .select_from(entry)
            .join(cap, (cap.node_id == entry.node_id) & (original_fingerprint == entry.fingerprint))
            .where(*scope)
            .order_by(entry.revision, cap.derivation_id)
            .limit(query.limit + 1)
        )
        return tuple(
            LedgerEntryReuseCandidate(UUID(id), UUID(derivation), revision, size)
            for id, derivation, revision, size in self.db.execute(statement)
        )
