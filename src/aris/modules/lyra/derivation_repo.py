import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, Text, case, cast, func, literal, select, text
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.derivation_schemas import (
    MAX_DERIVATION_INPUT_BYTES,
    MAX_DERIVATION_RESULT_BYTES,
    StoredUsageDerivation,
    UsageDerivationArtifact,
    UsageDerivationReceipt,
    canonical_derivation,
    derivation_fingerprint,
)
from aris.modules.lyra.models import UsageDerivation


class UsageDerivationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def request_expression(self) -> ColumnElement[str]:
        """Extract the identical canonical request without loading result bodies into Python."""
        row = UsageDerivation
        if self.session.get_bind().dialect.name == "postgresql":
            nested = func.json_extract_path_text(cast(row.canonical_result, JSON), "request")
        else:
            nested = func.json_extract(row.canonical_result, "$.request")
        return case(
            (row.input_in_result, func.coalesce(nested, literal(""))),
            else_=row.canonical_request,
        ).cast(Text)

    def lock(self, record_id: UUID) -> None:
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.lyra.derivation.lock\x00" + record_id.bytes).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SET LOCAL lock_timeout = '1000ms'"))
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        elif dialect != "sqlite":
            raise RuntimeError("unsupported derivation database")

    @staticmethod
    def _stored(row: dict[str, Any], *, duplicate: bool) -> StoredUsageDerivation:
        try:
            raw_input, raw_result = row["canonical_request"], row["canonical_result"]
            if (
                len(raw_result.encode()) > MAX_DERIVATION_RESULT_BYTES
                or derivation_fingerprint(raw_result, result=True) != row["result_fingerprint"]
            ):
                raise ValueError("invalid derivation fingerprints or size")
            artifact = UsageDerivationArtifact.model_validate(json.loads(raw_result))
            request = artifact.request
            nested_input = canonical_derivation(request)
            if row["input_in_result"]:
                if raw_input != "null":
                    raise ValueError("reconstructed input has a noncanonical storage marker")
                raw_input = nested_input
            if (
                len(raw_input.encode()) > MAX_DERIVATION_INPUT_BYTES
                or derivation_fingerprint(raw_input, result=False) != row["request_fingerprint"]
                or nested_input != raw_input
                or canonical_derivation(artifact) != raw_result
                or str(request.id) != row["id"]
                or len(request.sources) != row["source_count"]
                or request.identity_revision != row["identity_revision"]
                or request.as_of != utc(row["as_of"])
                or (request.sources[0].agent_id, request.sources[0].node_id)
                != (row["agent_id"], row["node_id"])
                or utc(row["created_at"]) < request.as_of
            ):
                raise ValueError("stored derivation metadata differs")
            return StoredUsageDerivation(
                artifact=artifact,
                receipt=UsageDerivationReceipt(
                    id=row["id"],
                    event_id=row["event_id"],
                    duplicate=duplicate,
                    created_at=utc(row["created_at"]),
                    source_count=row["source_count"],
                    request_fingerprint=row["request_fingerprint"],
                    result_fingerprint=row["result_fingerprint"],
                ),
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored usage derivation is inconsistent", 503
            ) from None

    def get(self, record_id: UUID, *, duplicate: bool = True) -> StoredUsageDerivation | None:
        row = (
            self.session.execute(
                select(*UsageDerivation.__table__.c).where(UsageDerivation.id == str(record_id))
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        self._require_artifact(record_id, row["canonical_result"])
        return self._stored(dict(row), duplicate=duplicate)

    def _require_artifact(self, id: UUID, raw: str) -> None:
        if raw.startswith('{"assessment_scope":"retired_derivation_artifact",'):
            if DerivationRetirementRepository(self.session).get(id) is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Derivation retirement receipt is missing", 503
                )
            raise DomainError("USAGE_DETAIL_EXPIRED", "Original derivation detail has expired", 410)

    def existing_receipt(self, id: UUID) -> UsageDerivationReceipt | None:
        try:
            original = self.get(id)
            return original.receipt if original else None
        except DomainError as error:
            if error.code != "USAGE_DETAIL_EXPIRED":
                raise
            retired = DerivationRetirementRepository(self.session).get(id)
            if retired is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Retired receipt is missing", 503
                ) from None
            return retired.provenance.receipt.model_copy(update={"duplicate": True})

    def get_many(self, record_ids: tuple[UUID, ...]) -> dict[UUID, StoredUsageDerivation]:
        """Bound original bodies before loading a small evidence set, never scan history."""
        if len(record_ids) > 128 or len(set(record_ids)) != len(record_ids):
            raise ValueError("derivation evidence requires at most 128 unique IDs")
        if not record_ids:
            return {}
        ids = tuple(str(i) for i in record_ids)
        sizes = self.session.execute(
            select(
                UsageDerivation.id,
                func.length(UsageDerivation.canonical_request),
                func.length(UsageDerivation.canonical_result),
            ).where(UsageDerivation.id.in_(ids))
        ).all()
        if sum(r[1] + r[2] for r in sizes) > 2 * 1024 * 1024:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Derivation evidence exceeds its budget", 503
            )
        rows = self.session.execute(
            select(*UsageDerivation.__table__.c).where(
                UsageDerivation.id.in_(tuple(r[0] for r in sizes))
            )
        ).mappings()
        result = {}
        for row in rows:
            id = UUID(row["id"])
            self._require_artifact(id, row["canonical_result"])
            result[id] = self._stored(dict(row), duplicate=True)
        return result

    def append(self, row: UsageDerivation) -> None:
        self.session.add(row)
