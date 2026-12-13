"""Explicit, bounded recovery generations preserve every original failure receipt."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.progress_log_schemas import ProgressLogScope

ACTION = "core.history.progress_scope_retry_requested"
ACTOR = "core-progress-log-recovery"
MAX_RECOVERIES = 8


class ProgressLogRecovery:
    def __init__(
        self,
        failure_count: Callable[[Session, ProgressLogScope], int],
        completed: Callable[[Session, ProgressLogScope], bool],
    ) -> None:
        self.failure_count, self.completed = failure_count, completed

    @staticmethod
    def _scope(base: ProgressLogScope, generation: int) -> ProgressLogScope:
        return base.model_copy(update={"id": uuid5(base.id, f"recovery-scope:{generation}")})

    @staticmethod
    def _changes(
        base: ProgressLogScope, previous: ProgressLogScope, generation: int
    ) -> dict[str, str | int | bool]:
        return {
            "base_scope_fingerprint": base.fingerprint,
            "previous_scope_fingerprint": previous.fingerprint,
            "scope_fingerprint": ProgressLogRecovery._scope(base, generation).fingerprint,
            "generation": generation,
        }

    def current(
        self, db: Session, base: ProgressLogScope, *, lock: bool = False
    ) -> ProgressLogScope:
        if lock and db.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.core.progress-recovery\x00" + base.id.bytes).digest()[:8],
                signed=True,
            )
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        ids = tuple(str(uuid5(base.id, f"recovery:{i}")) for i in range(1, MAX_RECOVERIES + 1))
        rows = {row.id: row for row in db.scalars(select(AuditEntry).where(AuditEntry.id.in_(ids)))}
        previous, gap = base, False
        for generation, id in enumerate(ids, start=1):
            row = rows.get(id)
            if row is None:
                gap = True
                continue
            if (
                gap
                or row.actor != ACTOR
                or row.action != ACTION
                or row.target != str(base.id)
                or row.request_id != str(previous.id)
                or row.changes != self._changes(base, previous, generation)
            ):
                raise DomainError("CONFLICT", "Original progress recovery history differs", 409)
            previous = self._scope(base, generation)
        return previous

    def retry_in_transaction(
        self,
        db: Session,
        base: ProgressLogScope,
        expected_id: UUID,
        expected_fingerprint: str,
    ) -> ProgressLogScope:
        previous = self.current(db, base, lock=True)
        if previous.id != expected_id or previous.fingerprint != expected_fingerprint:
            raise DomainError("CONFLICT", "Progress recovery scope changed", 409)
        if self.completed(db, previous) or self.failure_count(db, previous) != 3:
            raise DomainError("CONFLICT", "Only a stopped progress scope can be retried", 409)
        generation = 1 + next(
            (i for i in range(1, MAX_RECOVERIES + 1) if self._scope(base, i) == previous), 0
        )
        if generation > MAX_RECOVERIES:
            raise DomainError("CONFLICT", "Progress recovery history reached its bound", 409)
        current = self._scope(base, generation)
        db.add(
            AuditEntry(
                id=str(uuid5(base.id, f"recovery:{generation}")),
                actor=ACTOR,
                action=ACTION,
                target=str(base.id),
                request_id=str(previous.id),
                recorded_at=datetime.now(UTC),
                changes=self._changes(base, previous, generation),
            )
        )
        db.flush()
        return current
