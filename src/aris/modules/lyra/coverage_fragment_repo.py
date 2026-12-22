"""Lyra-owned compact captures; current source/ledger validation belongs to the service."""

import hashlib
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.coverage_fragment import MAX_FRAGMENT_BYTES, StoredCoverageFragment
from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


class CoverageFragmentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self, id: UUID) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.lyra.coverage.fragment\x00" + id.bytes).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def get(self, id: UUID) -> StoredCoverageFragment | None:
        table = CoverageFragmentRow.__table__
        row = (
            self.session.execute(select(*table.c).where(table.c.id == str(id)))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return self._decode(row)

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, StoredCoverageFragment]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Fragment lookup requires up to 128 explicit unique IDs")
        table = CoverageFragmentRow.__table__
        clause = table.c.id.in_(tuple(str(id) for id in ids))
        size = self.session.scalar(
            select(func.coalesce(func.sum(func.length(table.c.canonical_fragment)), 0)).where(
                clause
            )
        )
        if size is None or size * 4 > 32 * 1024 * 1024:
            raise DomainError(
                "USAGE_REPORT_TOO_LARGE", "Selected fragments exceed their read budget", 503
            )
        result = {}
        for row in self.session.execute(select(*table.c).where(clause)).mappings():
            value = self._decode(row)
            result[value.request.id] = value
        return result

    @staticmethod
    def decode_capture(row: RowMapping) -> StoredCoverageFragment | None:
        """Validate a fragment selected with capture_ aliases in a step query."""
        if row["capture_id"] is None:
            return None
        return CoverageFragmentRepository._decode(
            {col.name: row["capture_" + col.name] for col in CoverageFragmentRow.__table__.c}
        )

    @staticmethod
    def _decode(row: RowMapping | dict[str, Any]) -> StoredCoverageFragment:
        try:
            raw = row["canonical_fragment"]
            if len(raw.encode()) > MAX_FRAGMENT_BYTES:
                raise ValueError("oversized fragment")
            value = StoredCoverageFragment.model_validate_json(raw)
            fragment = value.fragment
            if canonical_trace(value) != raw or (
                str(value.request.id),
                str(value.event_id),
                fragment.configuration.trace.consumer_id,
                fragment.query.node_id,
                fragment.configuration.fingerprint,
                fragment.source.revision,
                fragment.ledger.revision,
                fragment.query.start_at,
                fragment.query.end_at,
                value.created_at,
                value.fingerprint,
            ) != (
                row["id"],
                row["event_id"],
                row["consumer_id"],
                row["node_id"],
                row["configuration_fingerprint"],
                row["source_revision"],
                row["ledger_revision"],
                utc(row["start_at"]),
                utc(row["end_at"]),
                utc(row["created_at"]),
                row["fingerprint"],
            ):
                raise ValueError("fragment metadata differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored coverage fragment is inconsistent", 503
            ) from None

    def append(self, value: StoredCoverageFragment) -> None:
        fragment = value.fragment
        self.session.add(
            CoverageFragmentRow(
                id=str(value.request.id),
                event_id=str(value.event_id),
                consumer_id=fragment.configuration.trace.consumer_id,
                node_id=fragment.query.node_id,
                configuration_fingerprint=fragment.configuration.fingerprint,
                source_revision=fragment.source.revision,
                ledger_revision=fragment.ledger.revision,
                start_at=fragment.query.start_at,
                end_at=fragment.query.end_at,
                created_at=value.created_at,
                fingerprint=value.fingerprint,
                canonical_fragment=canonical_trace(value),
            )
        )
