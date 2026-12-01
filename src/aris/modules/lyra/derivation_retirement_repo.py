"""Read exact compact success receipts without interpreting them as full artifacts."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_schemas import (
    DerivationRetirement,
    derivation_tombstone,
)
from aris.modules.lyra.models import UsageDerivation
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


def inconsistent_retired_derivation() -> DomainError:
    return DomainError(
        "DEPENDENCY_UNAVAILABLE", "Retired derivation provenance is inconsistent", 503
    )


class DerivationRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, id: UUID) -> DerivationRetirement | None:
        return self.get_many((id,)).get(id)

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, DerivationRetirement]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Retired derivations require at most 128 unique IDs")
        if not ids:
            return {}
        r, d = DerivationRetirementRow, UsageDerivation
        values = self.db.execute(
            select(r, *d.__table__.c)
            .join(d, d.id == r.derivation_id)
            .where(r.derivation_id.in_(tuple(str(id) for id in ids)))
        )
        result = {}
        for row in values:
            saved, original = row[0], row._mapping
            try:
                if len(saved.canonical_receipt.encode()) > 12288:
                    raise ValueError("oversized provenance")
                value = DerivationRetirement.model_validate_json(saved.canonical_receipt)
                p, receipt = value.provenance, value.provenance.receipt
                if (
                    canonical_trace(value) != saved.canonical_receipt
                    or derivation_tombstone(value) != saved.canonical_tombstone
                    or (
                        str(value.id),
                        str(p.id),
                        str(value.work_id),
                        str(value.recording.id),
                        p.node_id,
                        p.fingerprint,
                        value.fingerprint,
                        value.retired_at,
                    )
                    != (
                        saved.id,
                        saved.derivation_id,
                        saved.work_id,
                        saved.operation_id,
                        saved.node_id,
                        saved.provenance_fingerprint,
                        saved.fingerprint,
                        utc(saved.retired_at),
                    )
                    or (
                        str(receipt.id),
                        str(receipt.event_id),
                        p.node_id,
                        p.agent_id,
                        receipt.source_count,
                        p.identity_revision,
                        p.as_of,
                        receipt.created_at,
                        receipt.request_fingerprint,
                        receipt.result_fingerprint,
                        "null",
                        saved.canonical_tombstone,
                        True,
                    )
                    != tuple(
                        utc(original[key]) if key in {"as_of", "created_at"} else original[key]
                        for key in (
                            "id",
                            "event_id",
                            "node_id",
                            "agent_id",
                            "source_count",
                            "identity_revision",
                            "as_of",
                            "created_at",
                            "request_fingerprint",
                            "result_fingerprint",
                            "canonical_request",
                            "canonical_result",
                            "input_in_result",
                        )
                    )
                ):
                    raise ValueError("retained source differs")
                result[p.id] = value
            except (ValueError, TypeError, KeyError, RecursionError):
                raise inconsistent_retired_derivation() from None
        return result

    def append(self, value: DerivationRetirement) -> None:
        self.append_many((value,))

    def append_many(self, values: tuple[DerivationRetirement, ...]) -> None:
        ids = tuple(value.provenance.id for value in values)
        if not 1 <= len(values) <= 16 or len(set(ids)) != len(ids):
            raise ValueError("Retirement writes require at most 16 unique original artifacts")
        self.db.add_all(
            [
                DerivationRetirementRow(
                    derivation_id=str(value.provenance.id),
                    id=str(value.id),
                    work_id=str(value.work_id),
                    operation_id=str(value.recording.id),
                    node_id=value.provenance.node_id,
                    provenance_fingerprint=value.provenance.fingerprint,
                    fingerprint=value.fingerprint,
                    canonical_receipt=canonical_trace(value),
                    canonical_tombstone=derivation_tombstone(value),
                    retired_at=value.retired_at,
                )
                for value in values
            ]
        )
        self.db.flush()
        if self.get_many(ids) != {value.provenance.id: value for value in values}:
            raise inconsistent_retired_derivation()
