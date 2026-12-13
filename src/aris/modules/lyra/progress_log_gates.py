"""Normal source-lock competition is distinct from a failed proof or deletion."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError


@contextmanager
def progress_source_gates() -> Iterator[None]:
    try:
        yield
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == "55P03":
            raise DomainError(
                "PROGRESS_GATE_BUSY", "Original usage source gate is busy", 503
            ) from None
        raise
