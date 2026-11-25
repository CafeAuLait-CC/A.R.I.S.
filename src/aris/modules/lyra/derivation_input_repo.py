"""Bounded metadata, row locks and a one-way request-copy update."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, cast, func, select, text, update
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.derivation_input_schemas import DerivationInputTarget
from aris.modules.lyra.models import UsageDerivation


@dataclass(frozen=True)
class InputCopyMetadata:
    id: UUID
    node_id: str
    request_fingerprint: str
    result_fingerprint: str
    input_in_result: bool
    input_bytes: int
    result_bytes: int
    created_at: datetime

    @property
    def target(self) -> DerivationInputTarget:
        return DerivationInputTarget(
            id=self.id,
            request_fingerprint=self.request_fingerprint,
            result_fingerprint=self.result_fingerprint,
        )


class DerivationInputRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock_operation(self, id: UUID) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.lyra.derivation-input-copy\x00" + id.bytes).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def _columns(self) -> tuple[Any, ...]:
        row = UsageDerivation

        def size(column: Any) -> Any:
            return (
                func.octet_length(column)
                if self.session.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )

        return (
            row.id,
            row.node_id,
            row.request_fingerprint,
            row.result_fingerprint,
            row.input_in_result,
            size(row.canonical_request),
            size(row.canonical_result),
            row.created_at,
        )

    @staticmethod
    def _metadata(rows: Sequence[Any]) -> tuple[InputCopyMetadata, ...]:
        try:
            return tuple(
                InputCopyMetadata(
                    id=UUID(row[0]),
                    node_id=row[1],
                    request_fingerprint=row[2],
                    result_fingerprint=row[3],
                    input_in_result=row[4],
                    input_bytes=row[5],
                    result_bytes=row[6],
                    created_at=utc(row[7]),
                )
                for row in rows
            )
        except (ValueError, TypeError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Input-copy metadata differs", 503
            ) from None

    def candidates(self, node_id: str, limit: int) -> tuple[InputCopyMetadata, ...]:
        row = UsageDerivation
        return self._metadata(
            self.session.execute(
                select(*self._columns())
                .where(row.node_id == node_id, row.input_in_result.is_(False))
                .order_by(row.id)
                .limit(limit)
            ).all()
        )

    def locked(self, ids: tuple[UUID, ...]) -> tuple[InputCopyMetadata, ...]:
        row = UsageDerivation
        return self._metadata(
            self.session.execute(
                select(*self._columns())
                .where(row.id.in_(tuple(map(str, ids))))
                .order_by(row.id)
                .with_for_update()
            ).all()
        )

    def bodies(self, ids: tuple[UUID, ...]) -> tuple[dict[str, Any], ...]:
        return tuple(
            dict(row)
            for row in self.session.execute(
                select(*UsageDerivation.__table__.c).where(
                    UsageDerivation.id.in_(tuple(map(str, ids)))
                )
            ).mappings()
        )

    def clear_copies(self, ids: tuple[UUID, ...]) -> None:
        if not ids:
            return
        row = UsageDerivation
        changed = self.session.scalars(
            update(row)
            .where(row.id.in_(tuple(map(str, ids))), row.input_in_result.is_(False))
            .values(input_in_result=True, canonical_request="null")
            .returning(row.id)
        ).all()
        if set(changed) != set(map(str, ids)):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Input-copy storage changed", 503)
