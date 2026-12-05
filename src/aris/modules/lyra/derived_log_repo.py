"""Lyra-owned exact closure queries for original typed derived-log facts."""

import hashlib
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.models import (
    StableRecordingLinkRow,
    StableWindowAcceptanceRow,
    UsageDerivation,
    UsageLedgerOperationRow,
    UsageRecordingJobRow,
)


class DerivedLogClosureRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def lock(self, node: str, operations: tuple[UUID, ...], derivations: tuple[UUID, ...]) -> None:
        # Stable recording locks operation -> derivation -> node. Preserve that
        # order, batching identical producer advisory keys in one PG statement.
        ledger = UsageLedgerRepository(self.db)
        ledger.lock_operations(operations)
        if self.db.get_bind().dialect.name == "postgresql":
            keys = [
                int.from_bytes(
                    hashlib.sha256(b"aris.lyra.derivation.lock\x00" + id.bytes).digest()[:8],
                    signed=True,
                )
                for id in sorted(derivations, key=str)
            ]
            self.db.execute(
                text(
                    "SELECT pg_advisory_xact_lock(value) FROM "
                    "unnest(CAST(:keys AS bigint[])) WITH ORDINALITY "
                    "AS gates(value,n) ORDER BY n"
                ),
                {"keys": keys},
            )
        ledger.lock("node", node, timeout_ms=None)

    def retained(
        self, derivations: tuple[str, ...], operations: tuple[str, ...], windows: tuple[str, ...]
    ) -> tuple[set[str], set[str], set[str]]:
        derives = set(
            self.db.scalars(select(UsageDerivation.id).where(UsageDerivation.id.in_(derivations)))
        )
        ops = set(
            self.db.scalars(
                select(UsageLedgerOperationRow.id).where(UsageLedgerOperationRow.id.in_(operations))
            )
        )
        ops.update(
            self.db.scalars(
                select(UsageRecordingJobRow.id).where(UsageRecordingJobRow.id.in_(operations))
            )
        )
        ops.update(
            self.db.scalars(
                select(StableRecordingLinkRow.operation_id).where(
                    StableRecordingLinkRow.operation_id.in_(operations)
                )
            )
        )
        accepted = set(
            self.db.scalars(
                select(StableWindowAcceptanceRow.key).where(
                    StableWindowAcceptanceRow.key.in_(windows)
                )
            )
        )
        return derives, ops, accepted
