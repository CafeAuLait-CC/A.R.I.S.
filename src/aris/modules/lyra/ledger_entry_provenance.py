"""Exact original measurement recovery; an index is not new posting authority."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from aris.modules.lyra.derivation_retirement_schemas import DerivationRetirement
from aris.modules.lyra.ledger_plan import UsageMeasurementProposal
from aris.modules.lyra.ledger_schemas import (
    MAX_LEDGER_BYTES,
    PostedMeasurement,
    UsageLedgerEntry,
    UsagePostingConfiguration,
    canonical_ledger,
    make_ledger_entry,
)
from aris.modules.lyra.ledger_segment_schemas import LedgerEntryIndex, ledger_entry_index
from aris.modules.lyra.usage_intervals import IntervalContract


class LedgerEntryReuse(IntervalContract):
    assessment_scope: Literal["original_ledger_measurement_reuse"] = (
        "original_ledger_measurement_reuse"
    )
    retirement_eligibility_assessed: Literal[False] = False
    deletion_enabled: Literal[False] = False
    quota_usage_available: Literal[False] = False
    entry_id: UUID
    original_entry_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    derivation_retirement_id: UUID
    derivation_retirement_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    posting_configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_body_bytes: int = Field(ge=1, le=MAX_LEDGER_BYTES, strict=True)


def original_entry_from_index(
    point: LedgerEntryIndex,
    retained: DerivationRetirement,
    configuration: UsagePostingConfiguration,
    *,
    event_id: UUID,
    request_id: str,
) -> UsageLedgerEntry:
    """Recover only content matching the pre-existing entry's cryptographic hash.

    The caller must still validate the database row, full segment when retiring,
    source presence, chain and retention eligibility. This function cannot turn an
    index point into permission to post, reverse, or report complete quota usage.
    """
    point = LedgerEntryIndex.model_validate(point.model_dump(mode="json"))
    saved = DerivationRetirement.model_validate(retained.model_dump(mode="json"))
    config = UsagePostingConfiguration.model_validate(configuration.model_dump(mode="json"))
    receipt, provenance = saved.recording.ledger, saved.provenance
    if (
        point.kind != "measurement"
        or point.source_derivation_id != provenance.id
        or receipt.effect != "recorded"
        or receipt.entries != (point.entry_id,)
        or receipt.entry_fingerprints != (point.fingerprint,)
        or saved.entry_fingerprint != point.fingerprint
        or receipt.head.node_id != provenance.node_id
        or (receipt.head.revision, receipt.head.fingerprint) != (point.revision, point.fingerprint)
        # Posting stamps the entry before it finishes the immutable receipt.
        # The indexed timestamp is still authenticated by the exact entry hash.
        or receipt.created_at < point.recorded_at
        or config.fingerprint
        != saved.recording.acceptance.first_request.expected_recording_configuration_fingerprint
        or point.posting_configuration_fingerprint not in (None, config.fingerprint)
    ):
        raise ValueError("Index differs from the retained original measurement")
    measurement = UsageMeasurementProposal(
        **point.window(provenance.node_id).model_dump(),
        source_derivation_id=provenance.id,
        source_result_fingerprint=saved.recording.derivation_result_fingerprint,
        source_session_index=saved.recording.session_index,
        identity_revision=provenance.identity_revision,
    )
    entry = make_ledger_entry(
        id=point.entry_id,
        event_id=event_id,
        node_id=provenance.node_id,
        revision=point.revision,
        previous_fingerprint=point.previous_fingerprint,
        actor=receipt.actor,
        request_id=request_id,
        recorded_at=point.recorded_at,
        details=PostedMeasurement(measurement=measurement, configuration=config),
    )
    if (
        entry.fingerprint != point.fingerprint
        or ledger_entry_index(
            entry, include_posting_context=point.posting_configuration_fingerprint is not None
        )
        != point
    ):
        raise ValueError("Recovered content differs from the original entry fingerprint")
    return entry


def assess_entry_index_reuse(
    original: UsageLedgerEntry, point: LedgerEntryIndex, retained: DerivationRetirement
) -> LedgerEntryReuse:
    entry = UsageLedgerEntry.model_validate(original.model_dump(mode="json"))
    if not isinstance(entry.details, PostedMeasurement):
        raise ValueError("Reversal bodies do not reuse measurement provenance")
    recovered = original_entry_from_index(
        point,
        retained,
        entry.details.configuration,
        event_id=entry.event_id,
        request_id=entry.request_id,
    )
    raw = canonical_ledger(entry)
    if canonical_ledger(recovered) != raw:
        raise ValueError("Retained sources differ from this original measurement")
    return LedgerEntryReuse(
        entry_id=entry.id,
        original_entry_fingerprint=entry.fingerprint,
        derivation_retirement_id=retained.id,
        derivation_retirement_fingerprint=retained.fingerprint,
        posting_configuration_fingerprint=entry.details.configuration.fingerprint,
        original_body_bytes=len(raw.encode()),
    )
