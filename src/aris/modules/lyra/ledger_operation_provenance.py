"""Pure exact reuse of an existing success; not a retention permit or new measurement."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from aris.modules.lyra.derivation_retirement_schemas import DerivationRetirement
from aris.modules.lyra.ledger_schemas import (
    MAX_LEDGER_BYTES,
    StoredUsageOperation,
    UsagePostingRequest,
    canonical_ledger,
    ledger_fingerprint,
)
from aris.modules.lyra.usage_intervals import IntervalContract


class LedgerOperationReuse(IntervalContract):
    assessment_scope: Literal["original_ledger_operation_receipt_reuse"] = (
        "original_ledger_operation_receipt_reuse"
    )
    retirement_eligibility_assessed: Literal[False] = False
    deletion_enabled: Literal[False] = False
    quota_usage_available: Literal[False] = False
    operation_id: UUID
    derivation_retirement_id: UUID
    derivation_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_result_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_request_bytes: int = Field(ge=1, le=MAX_LEDGER_BYTES, strict=True)
    original_result_bytes: int = Field(ge=1, le=MAX_LEDGER_BYTES, strict=True)


def original_operation_from_retirement(value: DerivationRetirement) -> StoredUsageOperation:
    """Reconstruct only the exact request whose fingerprint the retained receipt binds.

    This does not verify a database row, current ledger head, expiry or source presence.
    Existing repository/service checks must still perform those checks before any replay.
    """
    saved = DerivationRetirement.model_validate(value.model_dump(mode="json"))
    recording = saved.recording
    request = UsagePostingRequest(
        id=recording.id,
        derivation_id=recording.request.derivation_id,
        session_index=recording.session_index,
        expected_result_fingerprint=recording.derivation_result_fingerprint,
        expected_configuration_fingerprint=(
            recording.acceptance.first_request.expected_recording_configuration_fingerprint
        ),
    )
    return StoredUsageOperation(request=request, receipt=recording.ledger)


def assess_operation_receipt_reuse(
    original: StoredUsageOperation, retained: DerivationRetirement
) -> LedgerOperationReuse:
    original = StoredUsageOperation.model_validate(original.model_dump(mode="json"))
    retained = DerivationRetirement.model_validate(retained.model_dump(mode="json"))
    recovered = original_operation_from_retirement(retained)
    request, result = canonical_ledger(original.request), canonical_ledger(original.receipt)
    if request != canonical_ledger(recovered.request) or result != canonical_ledger(
        recovered.receipt
    ):
        raise ValueError("Retained source differs from this original ledger operation")
    return LedgerOperationReuse(
        operation_id=original.request.id,
        derivation_retirement_id=retained.id,
        derivation_retirement_fingerprint=retained.fingerprint,
        original_request_fingerprint=original.receipt.request_fingerprint,
        original_result_fingerprint=ledger_fingerprint("original_operation_result", result),
        original_request_bytes=len(request.encode()),
        original_result_bytes=len(result.encode()),
    )
