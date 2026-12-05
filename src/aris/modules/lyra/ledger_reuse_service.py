"""Read-only exact receipt reuse diagnostics share one bounded ledger snapshot."""

from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.ledger_operation_provenance import assess_operation_receipt_reuse
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_reuse_repo import LedgerReuseRepository
from aris.modules.lyra.ledger_reuse_schemas import (
    InspectLedgerOperationReuse,
    LedgerOperationReusePage,
    LedgerReuseCursor,
)


class LedgerOperationReuseReader:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions = sessions
        self.clock = clock or (lambda: datetime.now(UTC))

    def inspect(self, query: InspectLedgerOperationReuse) -> LedgerOperationReusePage:
        query = InspectLedgerOperationReuse.model_validate(query.model_dump(mode="json"))
        at = self.clock()
        if at.utcoffset() is None:
            raise ValueError("Reuse diagnostics require an aware clock")
        deadline = monotonic() + 5

        def within() -> None:
            if monotonic() >= deadline:
                raise DomainError(
                    "DEADLINE_EXCEEDED", "Ledger reuse diagnostic deadline reached", 503
                )

        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                elif db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN"))
                transaction_budget(db, 100, 1000, 5000)
                candidates = LedgerReuseRepository(db).candidates(query)
                chosen = candidates[: query.limit]
                within()
                if sum(item.source_bytes for item in chosen) > 262144:
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE", "Reduce the ledger diagnostic page size", 503
                    )
                caps = DerivationRetirementRepository(db).get_many(
                    tuple(item.derivation_id for item in chosen)
                )
                operations = UsageLedgerRepository(db).operations(
                    tuple(item.operation_id for item in chosen)
                )
                result = []
                for item in chosen:
                    within()
                    cap, operation = caps.get(item.derivation_id), operations.get(item.operation_id)
                    if cap is None or operation is None or cap.provenance.node_id != query.node_id:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE",
                            "Ledger diagnostic sources are inconsistent",
                            503,
                        )
                    # The original repository already verified this exact receipt;
                    # its returned duplicate flag is presentation of a replay only.
                    original = operation.model_copy(
                        update={
                            "receipt": operation.receipt.model_copy(update={"duplicate": False})
                        }
                    )
                    result.append(assess_operation_receipt_reuse(original, cap))
                within()
                return LedgerOperationReusePage(
                    query=query,
                    read_at=at.astimezone(UTC),
                    operations=tuple(result),
                    original_body_bytes=sum(
                        item.original_request_bytes + item.original_result_bytes for item in result
                    ),
                    next=LedgerReuseCursor(
                        as_of=chosen[-1].as_of, derivation_id=chosen[-1].derivation_id
                    )
                    if len(candidates) > len(chosen)
                    else None,
                )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Ledger reuse diagnostic database is unavailable", 503
            ) from None
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Ledger diagnostic sources are inconsistent", 503
            ) from None
