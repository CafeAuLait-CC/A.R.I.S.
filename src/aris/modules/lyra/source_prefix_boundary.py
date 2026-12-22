"""Capture an exact sub-boundary of a genuine previously verified source prefix."""

import json
from datetime import datetime
from uuid import uuid4, uuid5

from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.time import utc
from aris.modules.lyra.coverage_stream_schemas import StreamSourceCursor
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.source_prefix_schemas import (
    AdvanceSourcePrefix,
    StoredSourcePrefix,
    source_prefix_fingerprint,
)
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConfiguration


def capture_source_boundary_in_transaction(
    db: Session,
    configuration: UsageTraceConfiguration,
    source: StreamSourceCursor,
    now: datetime,
) -> StoredSourcePrefix | None:
    """Keep the covering maximum as a conservative bound; never re-create raw evidence."""
    config = UsageTraceConfiguration.model_validate(configuration.model_dump())
    source = StreamSourceCursor.model_validate(source.model_dump())
    if now.utcoffset() is None:
        raise ValueError("Source boundary capture requires an aware clock")
    now = utc(now)
    id = uuid5(source.id, "verified_source_boundary/" + config.fingerprint)
    UsageTraceRepository(db).lock("source_prefix", str(id))
    repo = SourcePrefixRepository(db)
    existing = repo.latest(config, source.revision)
    if existing is not None and existing.reference().through_revision == source.revision:
        if StreamSourceCursor.of(existing.proofs[-1]) != source:
            raise DomainError("CONFLICT", "Exact source boundary differs", 409)
        return existing
    # Handoff freezes this consumer, including new sub-boundaries. Leave its day
    # intact and let discovery continue with other days in the same transaction.
    if AccountingClosureRepository(db).get(config.consumer_id) is not None:
        return None
    covering = repo.covering(config, source.revision)
    if covering is None:
        return None
    event = db.get(DomainEvent, str(covering.event_id))
    payload = {
        "checkpoint_id": str(covering.request.id),
        "node_id": config.node_id,
        "through_revision": covering.reference().through_revision,
        "fingerprint": covering.fingerprint,
        "source_deletion_enabled": False,
    }
    if (
        covering.configuration != config
        or covering.created_at > now
        or event is None
        or event.event_type != "lyra.usage.source_prefix_checkpointed"
        or event.event_version != 1
        or event.actor != "system:lyra"
        or event.aggregate_type != "usage_source_prefix"
        or event.aggregate_id != str(covering.request.id)
        or event.aggregate_version != 1
        or event.causation_id
        != str(covering.request.previous.id if covering.request.previous else covering.request.id)
        or utc(event.occurred_at) != covering.created_at
        or utc(event.recorded_at) != covering.created_at
        or json.dumps(event.payload, sort_keys=True, allow_nan=False)
        != json.dumps(payload, sort_keys=True, allow_nan=False)
    ):
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Original verified prefix authority differs", 503
        )
    previous = covering.request.previous
    if previous is not None:
        parent = repo.get(previous.id)
        if parent is None or parent.reference() != previous or parent.configuration != config:
            raise DomainError("CONFLICT", "Verified source boundary predecessor differs", 409)
    proofs = tuple(proof for proof in covering.proofs if proof.revision <= source.revision)
    if not proofs or StreamSourceCursor.of(proofs[-1]) != source:
        return None
    stored = TraceAttestationRepository(db).at_revisions(
        config.consumer_id, tuple(proof.revision for proof in proofs)
    )
    if any(stored.get(proof.revision) != proof for proof in proofs):
        raise DomainError("CONFLICT", "Verified boundary attestation differs", 409)
    request = AdvanceSourcePrefix(
        id=id,
        expected_configuration_fingerprint=config.fingerprint,
        previous=previous,
        limit=len(proofs),
    )
    draft = StoredSourcePrefix.model_construct(
        request=request,
        configuration=config,
        proofs=proofs,
        # The original maximum includes this entire prefix and possibly later
        # proofs. Keeping that upper bound can exclude less, never extra data.
        max_observed_at=covering.max_observed_at,
        event_id=uuid4(),
        created_at=now,
        fingerprint="0" * 64,
    )
    value = StoredSourcePrefix.model_validate(
        {**draft.model_dump(), "fingerprint": source_prefix_fingerprint(draft)}
    )
    action = "lyra.usage.source_prefix_boundary_checkpointed"
    changes = {
        **payload,
        "checkpoint_id": str(value.request.id),
        "through_revision": source.revision,
        "fingerprint": value.fingerprint,
        "covering_checkpoint_id": str(covering.request.id),
        "covering_checkpoint_fingerprint": covering.fingerprint,
        "maximum_is_conservative_bound": True,
    }
    db.add(
        DomainEvent(
            event_id=str(value.event_id),
            event_type=action,
            event_version=1,
            aggregate_type="usage_source_prefix",
            aggregate_id=str(id),
            aggregate_version=1,
            occurred_at=now,
            recorded_at=now,
            actor="system:lyra",
            correlation_id="source-boundary-" + str(source.id),
            causation_id=str(covering.event_id),
            payload=changes,
        )
    )
    db.flush()
    repo.append(value)
    db.add(OutboxEntry(event_id=str(value.event_id), created_at=now))
    db.add(
        AuditEntry(
            id=str(uuid4()),
            actor="system:lyra",
            action=action,
            target=str(id),
            request_id="source-boundary-" + str(source.id),
            recorded_at=now,
            changes=changes,
        )
    )
    db.flush()
    return value
