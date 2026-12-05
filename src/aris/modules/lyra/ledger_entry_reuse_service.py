"""A bounded snapshot verifies exact entry recovery; it cannot authorize retirement."""

from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.ledger_entry_provenance import assess_entry_index_reuse
from aris.modules.lyra.ledger_entry_reuse_repo import LedgerEntryReuseRepository
from aris.modules.lyra.ledger_entry_reuse_schemas import (
    IndexedEntryReuse,
    InspectLedgerEntryReuse,
    LedgerEntryReusePage,
)
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository


class LedgerEntryReuseReader:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions = sessions
        self.clock = clock or (lambda: datetime.now(UTC))

    def inspect(self, query: InspectLedgerEntryReuse) -> LedgerEntryReusePage:
        query = InspectLedgerEntryReuse.model_validate(query.model_dump(mode="json"))
        at = self.clock()
        if at.utcoffset() is None:
            raise ValueError("Entry reuse diagnostics require an aware clock")
        deadline = monotonic() + 5

        def within() -> None:
            if monotonic() >= deadline:
                raise DomainError(
                    "DEADLINE_EXCEEDED", "Entry reuse diagnostic deadline reached", 503
                )

        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                elif db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN"))
                transaction_budget(db, 100, 1000, 5000)
                candidates = LedgerEntryReuseRepository(db).candidates(query)
                chosen = candidates[: query.limit]
                within()
                size = sum(item.source_bytes for item in chosen)
                if size >= 262144:
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE", "Reduce the entry diagnostic page size", 503
                    )
                caps = DerivationRetirementRepository(db).get_many(
                    tuple(item.derivation_id for item in chosen)
                )
                entries = UsageLedgerRepository(db).entries(tuple(item.entry_id for item in chosen))
                segments = LedgerSegmentRepository(db).covering_many(
                    query.node_id, tuple(item.revision for item in chosen), max_bytes=524288 - size
                )
                result = []
                for item in chosen:
                    within()
                    cap, entry = caps.get(item.derivation_id), entries.get(item.entry_id)
                    matches = [
                        (segment, point)
                        for segment in segments
                        for point in segment.entries
                        if point.entry_id == item.entry_id
                    ]
                    if (
                        cap is None
                        or entry is None
                        or entry.node_id != query.node_id
                        or entry.revision != item.revision
                        or cap.provenance.node_id != query.node_id
                        or len(matches) != 1
                    ):
                        raise ValueError("Missing or inconsistent retained entry source")
                    segment, point = matches[0]
                    reuse = assess_entry_index_reuse(entry, point, cap)
                    result.append(
                        IndexedEntryReuse(
                            **reuse.model_dump(),
                            revision=entry.revision,
                            segment_id=segment.request.id,
                            segment_fingerprint=segment.fingerprint,
                        )
                    )
                within()
                return LedgerEntryReusePage(
                    query=query,
                    read_at=at.astimezone(UTC),
                    entries=tuple(result),
                    original_body_bytes=sum(entry.original_body_bytes for entry in result),
                    next_revision=chosen[-1].revision if len(candidates) > len(chosen) else None,
                )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Entry reuse diagnostic database is unavailable", 503
            ) from None
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Entry diagnostic sources are inconsistent", 503
            ) from None
