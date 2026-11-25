"""Preserve exact artifacts and receipts while dropping only an identical request copy."""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.derivation_input_repo import DerivationInputRepository
from aris.modules.lyra.derivation_input_schemas import (
    MAX_INPUT_COPY_BYTES,
    DeduplicateDerivationInputs,
    DerivationInputMaintenanceContext,
    DerivationInputReceipt,
)
from aris.modules.lyra.derivation_repo import UsageDerivationRepository

ACTION = "lyra.usage.derivation_inputs_deduplicated"


class DerivationInputMaintenance:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions, self.clock = sessions, clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Input-copy maintenance requires an aware clock")
        return value.astimezone(UTC)

    @staticmethod
    def _failure(error: DBAPIError) -> DomainError:
        return DomainError(database_failure(error), "Input-copy database is unavailable", 503)

    def prepare(self, node_id: str, *, limit: int = 32) -> DeduplicateDerivationInputs | None:
        if not node_id or len(node_id) > 128 or any(char.isspace() for char in node_id):
            raise ValueError("Input-copy maintenance requires an explicit node")
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("Input-copy maintenance requires at most 128 records")
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1000, 5000)
                candidates = DerivationInputRepository(db).candidates(node_id, limit)
                selected = []
                size = 0
                for row in candidates:
                    current = row.input_bytes + row.result_bytes
                    if not 0 < current <= MAX_INPUT_COPY_BYTES:
                        raise DomainError(
                            "USAGE_SOURCE_TOO_LARGE", "Input copy exceeds its budget", 503
                        )
                    if size + current > MAX_INPUT_COPY_BYTES:
                        break
                    selected.append(row.target)
                    size += current
                if not selected:
                    return None
                return DeduplicateDerivationInputs(
                    id=uuid4(), node_id=node_id, targets=tuple(selected)
                )
        except DBAPIError as error:
            raise self._failure(error) from None

    def compact(
        self, context: DerivationInputMaintenanceContext, request: DeduplicateDerivationInputs
    ) -> DerivationInputReceipt:
        context = DerivationInputMaintenanceContext.model_validate(context.model_dump(mode="json"))
        request = DeduplicateDerivationInputs.model_validate(request.model_dump(mode="json"))
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN IMMEDIATE"))
                transaction_budget(db, 1000, 2000, 30000)
                repo = DerivationInputRepository(db)
                repo.lock_operation(request.id)
                targets = {row.id: row for row in request.targets}
                rows = repo.locked(tuple(targets))
                if len(rows) != len(targets) or any(
                    row.node_id != request.node_id or row.target != targets[row.id] for row in rows
                ):
                    raise DomainError("CONFLICT", "Original input-copy binding differs", 409)
                saved = db.get(AuditEntry, str(request.id))
                if saved is not None:
                    if (
                        (saved.actor, saved.action, saved.target)
                        != (context.actor, ACTION, request.node_id)
                        or saved.changes.get("request_fingerprint") != request.fingerprint
                        or any(not row.input_in_result for row in rows)
                    ):
                        raise DomainError("CONFLICT", "Input-copy operation differs", 409)
                    count = saved.changes.get("inputs_deduplicated")
                    removed_bytes = saved.changes.get("bytes_removed")
                    if (
                        type(count) is not int
                        or not 0 <= count <= len(rows)
                        or type(removed_bytes) is not int
                        or not 0 <= removed_bytes <= MAX_INPUT_COPY_BYTES
                    ):
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Saved input-copy receipt differs", 503
                        )
                    return DerivationInputReceipt(
                        id=request.id,
                        node_id=request.node_id,
                        inputs_deduplicated=count,
                        bytes_removed=removed_bytes,
                        duplicate=True,
                    )
                if sum(row.input_bytes + row.result_bytes for row in rows) > MAX_INPUT_COPY_BYTES:
                    raise DomainError(
                        "USAGE_SOURCE_TOO_LARGE", "Input copies exceed their body budget", 503
                    )
                now = self._now()
                if any(row.created_at > now for row in rows):
                    raise DomainError("CONFLICT", "Input-copy evidence is not reached", 409)
                for body in repo.bodies(tuple(targets)):
                    UsageDerivationRepository._stored(body, duplicate=True)
                clearing = tuple(row.id for row in rows if not row.input_in_result)
                removed = sum(row.input_bytes - 4 for row in rows if not row.input_in_result)
                repo.clear_copies(clearing)
                db.add(
                    AuditEntry(
                        id=str(request.id),
                        actor=context.actor,
                        action=ACTION,
                        target=request.node_id,
                        request_id=context.request_id,
                        recorded_at=now,
                        changes={
                            "request_fingerprint": request.fingerprint,
                            "inputs_deduplicated": len(clearing),
                            "bytes_removed": removed,
                        },
                    )
                )
                commit_owned_transaction(db)
                return DerivationInputReceipt(
                    id=request.id,
                    node_id=request.node_id,
                    inputs_deduplicated=len(clearing),
                    bytes_removed=removed,
                    duplicate=False,
                )
        except DBAPIError as error:
            raise self._failure(error) from None
