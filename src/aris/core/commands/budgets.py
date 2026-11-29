from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError

_OWNED_BUDGET = "aris.owned_transaction_budget"


@dataclass(frozen=True)
class _OwnedBudget:
    transaction: object
    transaction_ms: int
    deadline: float


@contextmanager
def owned_transaction_budget(
    session: Session, lock_ms: int, statement_ms: int, transaction_ms: int
) -> Iterator[None]:
    """Keep one owner's transaction ceiling when nested readers set operation budgets.

    Enter immediately after the owner begins its isolation-level transaction.
    Statement/lock budgets remain bounded by each reader and the owner's deadline.
    """
    if transaction_ms < 1 or session.get_transaction() is None:
        raise ValueError("Owned budget requires an explicitly begun positive transaction")
    if _OWNED_BUDGET in session.info:
        raise ValueError("Transaction already has an owning budget")
    budget = _OwnedBudget(
        session.get_transaction(), transaction_ms, monotonic() + transaction_ms / 1000
    )
    session.info[_OWNED_BUDGET] = budget
    try:
        transaction_budget(session, lock_ms, statement_ms, transaction_ms)
        yield
    finally:
        session.info.pop(_OWNED_BUDGET, None)


def transaction_budget(
    session: Session, lock_ms: int, statement_ms: int, transaction_ms: int
) -> None:
    budget = session.info.get(_OWNED_BUDGET)
    if budget is not None:
        if (
            not isinstance(budget, _OwnedBudget)
            or budget.transaction is not session.get_transaction()
        ):
            raise DomainError("CONFLICT", "Transaction budget owner changed", 409)
        remaining = int((budget.deadline - monotonic()) * 1000)
        if remaining < 1:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Transaction owner budget elapsed", 503)
        lock_ms, statement_ms = min(lock_ms, remaining), min(statement_ms, remaining)
        transaction_ms = budget.transaction_ms
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text(
                "SELECT set_config('lock_timeout', :lock, true), "
                "set_config('statement_timeout', :statement, true), "
                "set_config('transaction_timeout', :transaction, true)"
            ),
            {
                "lock": f"{lock_ms}ms",
                "statement": f"{statement_ms}ms",
                "transaction": f"{transaction_ms}ms",
            },
        )
    elif session.get_bind().dialect.name != "sqlite":
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Unsupported command database", 503)


def database_failure(error: DBAPIError) -> str:
    state = getattr(error.orig, "sqlstate", None)
    if (
        state in {"40P01", "40001", "55P03", "57014", "25P04"}
        or error.connection_invalidated
        or (isinstance(state, str) and state.startswith("08"))
    ):
        return "RETRYABLE_DATABASE_ERROR"
    return "INTERNAL_ERROR"
