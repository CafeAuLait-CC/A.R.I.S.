"""Validate a retired body against its existing immutable original-success receipt."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.acceptance_retirement_models import AcceptanceRetirementRow
from aris.modules.lyra.acceptance_retirement_schemas import (
    AcceptanceRetirement,
    acceptance_tombstone,
)
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetirement
from aris.modules.lyra.models import StableWindowAcceptanceRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


class AcceptanceRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, key: str) -> tuple[AcceptanceRetirement, DerivationRetirement] | None:
        return self.get_many((key,)).get(key)

    def get_many(
        self, keys: tuple[str, ...]
    ) -> dict[str, tuple[AcceptanceRetirement, DerivationRetirement]]:
        if len(keys) > 128 or len(set(keys)) != len(keys):
            raise ValueError("Retired acceptance reads require at most 128 unique keys")
        if not keys:
            return {}
        r, a = AcceptanceRetirementRow, StableWindowAcceptanceRow
        rows = self.db.execute(
            select(r, *a.__table__.c).join(a, a.key == r.key).where(r.key.in_(keys))
        ).all()
        derivations = DerivationRetirementRepository(self.db).get_many(
            tuple(UUID(row[0].derivation_id) for row in rows)
        )
        result = {}
        try:
            for row in rows:
                stored, original = row[0], row._mapping
                if len(stored.canonical_receipt.encode()) > 2048:
                    raise ValueError("oversized retirement link")
                value = AcceptanceRetirement.model_validate_json(stored.canonical_receipt)
                cap = derivations.get(value.derivation_id)
                if cap is None:
                    raise ValueError("original success is missing")
                receipt = cap.recording.acceptance
                first = receipt.first_request
                if (
                    canonical_trace(value) != stored.canonical_receipt
                    or acceptance_tombstone(value) != stored.canonical_tombstone
                    or (
                        value.key,
                        str(value.id),
                        str(value.work_id),
                        str(value.derivation_id),
                        value.fingerprint,
                        value.retired_at,
                    )
                    != (
                        stored.key,
                        stored.id,
                        stored.work_id,
                        stored.derivation_id,
                        stored.fingerprint,
                        utc(stored.retired_at),
                    )
                    or value.derivation_retirement_id != cap.id
                    or value.derivation_retirement_fingerprint != cap.fingerprint
                    or value.work_id != cap.work_id
                    or value.retired_at < cap.retired_at
                    or value.key != cap.recording.request.key
                    or (
                        receipt.key,
                        value.layout_key,
                        cap.provenance.node_id,
                        first.window.reference.run_id,
                        first.expected_recording_configuration_fingerprint,
                        first.identity_revision,
                        str(receipt.event_id),
                        receipt.created_at,
                        receipt.fingerprint,
                        stored.canonical_tombstone,
                    )
                    != tuple(
                        utc(original[key]) if key == "created_at" else original[key]
                        for key in (
                            "key",
                            "layout_key",
                            "node_id",
                            "run_id",
                            "configuration_fingerprint",
                            "identity_revision",
                            "event_id",
                            "created_at",
                            "fingerprint",
                            "canonical_record",
                        )
                    )
                ):
                    raise ValueError("retired acceptance metadata differs")
                result[value.key] = (value, cap)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Retired acceptance is inconsistent", 503
            ) from None
        return result

    def append_many(self, values: tuple[AcceptanceRetirement, ...]) -> None:
        keys = tuple(value.key for value in values)
        if not 1 <= len(values) <= 16 or len(set(keys)) != len(keys):
            raise ValueError("Acceptance retirement requires at most 16 unique keys")
        self.db.add_all(
            [
                AcceptanceRetirementRow(
                    key=value.key,
                    id=str(value.id),
                    work_id=str(value.work_id),
                    derivation_id=str(value.derivation_id),
                    fingerprint=value.fingerprint,
                    canonical_receipt=canonical_trace(value),
                    canonical_tombstone=acceptance_tombstone(value),
                    retired_at=value.retired_at,
                )
                for value in values
            ]
        )
        self.db.flush()
        stored = self.get_many(keys)
        if {key: pair[0] for key, pair in stored.items()} != {value.key: value for value in values}:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Acceptance retirement was not saved", 503)
