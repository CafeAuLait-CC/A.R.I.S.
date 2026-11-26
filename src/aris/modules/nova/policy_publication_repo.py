"""Immutable Nova publication records and a serialized per-workspace channel."""

import hashlib
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.models import PolicyPublicationRow
from aris.modules.nova.policy_history_record_schemas import canonical_history_record
from aris.modules.nova.policy_publication_schemas import (
    MAX_PUBLICATION_BYTES,
    StoredPolicyPublication,
)


class PolicyPublicationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock_channel(self, namespace: str, name: str) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(
                    ("aris.policy.shadow\0" + namespace + "\0" + name).encode()
                ).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    @staticmethod
    def _metadata(value: StoredPolicyPublication) -> dict[str, str | int | None]:
        return {
            "id": str(value.id),
            "namespace": value.requirements.review.namespace.namespace,
            "name": value.request.source.name,
            "revision": value.revision,
            "source_id": str(value.source_id),
            "source_version": value.request.source.version,
            "source_fingerprint": value.request.expected_source_fingerprint,
            "previous_id": str(value.request.expected_current.id)
            if value.request.expected_current
            else None,
            "published_by": str(value.published_by),
            "command_id": str(value.command_id),
            "fingerprint": value.fingerprint,
        }

    def _decode(self, row: RowMapping | None) -> StoredPolicyPublication | None:
        if row is None:
            return None
        try:
            raw = row["canonical_publication"]
            if len(raw.encode()) > MAX_PUBLICATION_BYTES:
                raise ValueError("publication exceeds size limit")
            value = StoredPolicyPublication.model_validate_json(raw)
            if (
                raw != canonical_history_record(value)
                or any(row[key] != item for key, item in self._metadata(value).items())
                or utc(row["published_at"]) != value.published_at
            ):
                raise ValueError("publication metadata differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored policy publication is inconsistent", 503
            ) from None

    def get(self, namespace: str, name: str, id: UUID) -> StoredPolicyPublication | None:
        return self._decode(
            self.session.execute(
                select(*PolicyPublicationRow.__table__.c).where(
                    PolicyPublicationRow.namespace == namespace,
                    PolicyPublicationRow.name == name,
                    PolicyPublicationRow.id == str(id),
                )
            )
            .mappings()
            .one_or_none()
        )

    def command(self, id: UUID) -> StoredPolicyPublication | None:
        return self._decode(
            self.session.execute(
                select(*PolicyPublicationRow.__table__.c).where(
                    PolicyPublicationRow.command_id == str(id)
                )
            )
            .mappings()
            .one_or_none()
        )

    def current(self, namespace: str, name: str) -> StoredPolicyPublication | None:
        values = self.page(namespace, name, None, 1)
        return values[0] if values else None

    def page(
        self,
        namespace: str,
        name: str,
        before: int | None,
        limit: int,
    ) -> tuple[StoredPolicyPublication, ...]:
        row = PolicyPublicationRow
        statement = select(*row.__table__.c).where(row.namespace == namespace, row.name == name)
        if before is not None:
            statement = statement.where(row.revision < before)
        rows = self.session.execute(
            statement.order_by(row.revision.desc()).limit(limit + 1)
        ).mappings()
        values = tuple(self._decode(value) for value in rows)
        assert all(value is not None for value in values)
        return tuple(value for value in values if value is not None)

    def insert(self, value: StoredPolicyPublication) -> bool:
        dialect = self.session.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError("unsupported policy publication database")
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        return (
            self.session.scalar(
                insert(PolicyPublicationRow)
                .values(
                    **self._metadata(value),
                    published_at=value.published_at,
                    canonical_publication=canonical_history_record(value),
                )
                .on_conflict_do_nothing(index_elements=["command_id"])
                .returning(PolicyPublicationRow.id)
            )
            is not None
        )
