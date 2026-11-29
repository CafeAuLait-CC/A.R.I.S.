"""Nova-owned formal selection history and its shared/exclusive channel lock."""

import hashlib
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.policy_enforcement_models import PolicyEnforcementRow
from aris.modules.nova.policy_enforcement_schemas import (
    MAX_ENFORCEMENT_BYTES,
    StoredPolicyEnforcement,
)
from aris.modules.nova.policy_history_record_schemas import canonical_history_record


class PolicyEnforcementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def lock_channel(self, namespace: str, name: str, *, shared: bool = False) -> None:
        dialect = self.db.get_bind().dialect.name
        if dialect == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(
                    ("aris.policy.enforced\x00" + namespace + "\x00" + name).encode()
                ).digest()[:8],
                signed=True,
            )
            function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
            self.db.execute(text("SELECT " + function + "(:key)"), {"key": key})
        elif dialect != "sqlite":
            raise RuntimeError("unsupported policy enforcement database")

    @staticmethod
    def _metadata(value: StoredPolicyEnforcement) -> dict[str, str | int | bool | None]:
        request = value.request
        return {
            "id": str(value.id),
            "namespace": value.requirements.runtime.namespace.namespace,
            "name": request.name,
            "revision": value.revision,
            "enabled": request.enabled,
            "source_id": str(value.source_id) if value.source_id is not None else None,
            "source_version": request.source.version if request.source is not None else None,
            "source_fingerprint": request.expected_source_fingerprint,
            "shadow_publication_id": str(request.expected_shadow.id)
            if request.expected_shadow is not None
            else None,
            "previous_id": str(request.expected_current.id)
            if request.expected_current is not None
            else None,
            "published_by": str(value.published_by),
            "command_id": str(value.command_id),
            "requirements_fingerprint": value.requirements.fingerprint,
            "runtime_fingerprint": value.requirements.runtime.fingerprint,
            "fingerprint": value.fingerprint,
        }

    @classmethod
    def _decode(cls, row: RowMapping | None) -> StoredPolicyEnforcement | None:
        if row is None:
            return None
        try:
            raw = row["canonical_enforcement"]
            if len(raw.encode()) > MAX_ENFORCEMENT_BYTES:
                raise ValueError("formal selection exceeds its size limit")
            value = StoredPolicyEnforcement.model_validate_json(raw)
            if (
                canonical_history_record(value) != raw
                or any(row[key] != item for key, item in cls._metadata(value).items())
                or utc(row["published_at"]) != value.published_at
            ):
                raise ValueError("formal selection metadata differs from its immutable body")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored formal policy selection is inconsistent", 503
            ) from None

    def get(self, namespace: str, name: str, id: UUID) -> StoredPolicyEnforcement | None:
        row = PolicyEnforcementRow
        return self._decode(
            self.db.execute(
                select(*row.__table__.c).where(
                    row.namespace == namespace, row.name == name, row.id == str(id)
                )
            )
            .mappings()
            .one_or_none()
        )

    def command(self, id: UUID) -> StoredPolicyEnforcement | None:
        row = PolicyEnforcementRow
        return self._decode(
            self.db.execute(select(*row.__table__.c).where(row.command_id == str(id)))
            .mappings()
            .one_or_none()
        )

    def page(
        self, namespace: str, name: str, before: int | None, limit: int
    ) -> tuple[StoredPolicyEnforcement, ...]:
        row = PolicyEnforcementRow
        statement = select(*row.__table__.c).where(row.namespace == namespace, row.name == name)
        if before is not None:
            statement = statement.where(row.revision < before)
        values = tuple(
            self._decode(row)
            for row in self.db.execute(
                statement.order_by(row.revision.desc()).limit(limit + 1)
            ).mappings()
        )
        return tuple(value for value in values if value is not None)

    def current(self, namespace: str, name: str) -> StoredPolicyEnforcement | None:
        values = self.page(namespace, name, None, 1)
        return values[0] if values else None

    def insert(self, value: StoredPolicyEnforcement) -> bool:
        dialect = self.db.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError("unsupported policy enforcement database")
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        raw = canonical_history_record(value)
        if len(raw.encode()) > MAX_ENFORCEMENT_BYTES:
            raise DomainError("VALIDATION_ERROR", "Formal selection exceeds its size budget", 422)
        return (
            self.db.scalar(
                insert(PolicyEnforcementRow)
                .values(
                    **self._metadata(value),
                    published_at=value.published_at,
                    canonical_enforcement=raw,
                )
                .on_conflict_do_nothing(index_elements=["command_id"])
                .returning(PolicyEnforcementRow.id)
            )
            is not None
        )
