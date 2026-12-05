"""Pure original ledger metadata verification, shared by full and reconstructed reads."""

import json
from typing import Any

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.ledger_schemas import (
    MAX_LEDGER_BYTES,
    PostedMeasurement,
    ReversedMeasurement,
    UsageLedgerEntry,
    canonical_ledger,
    measurement_key,
)


def decode_ledger_entry(row: dict[str, Any]) -> UsageLedgerEntry:
    try:
        raw = row["canonical_entry"]
        if len(raw.encode()) > MAX_LEDGER_BYTES:
            raise ValueError("oversized ledger entry")
        entry = UsageLedgerEntry.model_validate(json.loads(raw))
        window = entry.details.measurement
        if (
            canonical_ledger(entry) != raw
            or (
                str(entry.id),
                str(entry.event_id),
                entry.node_id,
                entry.revision,
                entry.details.kind,
                entry.fingerprint,
                entry.previous_fingerprint,
            )
            != (
                row["id"],
                row["event_id"],
                row["node_id"],
                row["revision"],
                row["kind"],
                row["fingerprint"],
                row["previous_fingerprint"],
            )
            or (window.gpu_uuid, str(window.owner_id), window.observed_microseconds)
            != (row["gpu_uuid"], row["owner_id"], row["observed_microseconds"])
            or (window.start_at, window.end_at, entry.recorded_at)
            != (utc(row["start_at"]), utc(row["end_at"]), utc(row["recorded_at"]))
            or row["measurement_key"]
            != (measurement_key(window) if isinstance(entry.details, PostedMeasurement) else None)
            or row["target_id"]
            != (
                str(entry.details.target_id)
                if isinstance(entry.details, ReversedMeasurement)
                else None
            )
            or row["target_kind"]
            != ("measurement" if isinstance(entry.details, ReversedMeasurement) else None)
        ):
            raise ValueError("ledger metadata differs from its canonical entry")
        return entry
    except (ValueError, TypeError, KeyError, RecursionError):
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Stored usage ledger is inconsistent", 503
        ) from None
