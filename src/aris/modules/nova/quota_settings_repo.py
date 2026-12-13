"""Exact settings history and a unified current formal policy selection."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.policy_enforcement_repo import PolicyEnforcementRepository
from aris.modules.nova.policy_enforcement_schemas import StoredPolicyEnforcement
from aris.modules.nova.policy_history_record_schemas import canonical_history_record
from aris.modules.nova.quota_settings_models import QuotaSettingsRow
from aris.modules.nova.quota_settings_schemas import MAX_QUOTA_SETTINGS_BYTES, StoredQuotaSettings

ActiveQuotaSelection = StoredPolicyEnforcement | StoredQuotaSettings


class QuotaSettingsRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _metadata(value: StoredQuotaSettings) -> dict[str, str | int | None]:
        return {
            "id": str(value.id),
            "namespace": value.namespace.namespace,
            "name": value.change.name,
            "revision": value.revision,
            "source_id": str(value.source_id),
            "source_version": value.source.version,
            "source_fingerprint": value.source_fingerprint,
            "previous_id": str(value.change.expected_current.id),
            "previous_settings_id": str(value.previous_settings_id)
            if value.previous_settings_id
            else None,
            "legacy_anchor_id": str(value.legacy_anchor.id),
            "published_by": str(value.published_by),
            "command_id": str(value.command_id),
            "runtime_fingerprint": value.runtime.fingerprint,
            "fingerprint": value.fingerprint,
        }

    @classmethod
    def _decode(cls, row: RowMapping | None) -> StoredQuotaSettings | None:
        if row is None:
            return None
        try:
            raw = row["canonical_settings"]
            if len(raw.encode()) > MAX_QUOTA_SETTINGS_BYTES:
                raise ValueError("Settings exceed the size limit")
            value = StoredQuotaSettings.model_validate_json(raw)
            if (
                canonical_history_record(value) != raw
                or any(row[key] != item for key, item in cls._metadata(value).items())
                or utc(row["published_at"]) != value.published_at
            ):
                raise ValueError("Settings metadata differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored quota settings are inconsistent", 503
            ) from None

    def page(
        self, namespace: str, name: str, before: int | None, limit: int
    ) -> tuple[StoredQuotaSettings, ...]:
        row = QuotaSettingsRow
        query = select(*row.__table__.c).where(row.namespace == namespace, row.name == name)
        if before is not None:
            query = query.where(row.revision < before)
        values = self.db.execute(query.order_by(row.revision.desc()).limit(limit + 1)).mappings()
        return tuple(value for row in values if (value := self._decode(row)) is not None)

    def current(self, namespace: str, name: str) -> StoredQuotaSettings | None:
        values = self.page(namespace, name, None, 1)
        return values[0] if values else None

    def command(self, command_id: UUID) -> StoredQuotaSettings | None:
        return self._decode(
            self.db.execute(
                select(*QuotaSettingsRow.__table__.c).where(
                    QuotaSettingsRow.command_id == str(command_id)
                )
            )
            .mappings()
            .one_or_none()
        )

    def insert(self, value: StoredQuotaSettings) -> bool:
        dialect = self.db.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError("Unsupported quota settings database")
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        raw = canonical_history_record(value)
        if len(raw.encode()) > MAX_QUOTA_SETTINGS_BYTES:
            raise DomainError("VALIDATION_ERROR", "Quota settings exceed their size limit", 422)
        return (
            self.db.scalar(
                insert(QuotaSettingsRow)
                .values(
                    **self._metadata(value), published_at=value.published_at, canonical_settings=raw
                )
                .on_conflict_do_nothing(index_elements=["command_id"])
                .returning(QuotaSettingsRow.id)
            )
            is not None
        )


class ActiveQuotaRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def lock_channel(self, namespace: str, name: str, *, shared: bool = False) -> None:
        PolicyEnforcementRepository(self.db).lock_channel(namespace, name, shared=shared)

    def current(self, namespace: str, name: str) -> ActiveQuotaSelection | None:
        old = PolicyEnforcementRepository(self.db).current(namespace, name)
        direct = QuotaSettingsRepository(self.db).current(namespace, name)
        if direct is None:
            return old
        if old is None or direct.legacy_anchor != old.reference or direct.revision <= old.revision:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Quota policy predecessor changed unexpectedly", 503
            )
        return direct
