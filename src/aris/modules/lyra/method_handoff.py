"""Preserve one verified old prefix while a new accounting method starts after it."""

from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.history_schemas import (
    HistoricalMappingCapture,
    HistoricalMappingStabilityQuery,
)
from aris.core.access.history_service import NodeUserHistoryService
from aris.core.contracts import DomainError
from aris.modules.lyra.captured_ledger_repo import CapturedLedgerRepository
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerWindow
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.usage_intervals import _reference
from aris.modules.lyra.window_schemas import UsageWindowQuery, WindowCoverageCell
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow
from aris.modules.vega.usage_schemas import UsageObservationQuery
from aris.modules.vega.usage_service import VegaUsageObservations


def verified_method_predecessor(
    db: Session,
    configuration: ProcessingCoverageConfiguration,
    ledger: UsageLedgerHead,
    read_at: datetime,
    *,
    sessions: sessionmaker[Session],
) -> StoredUsageWindow:
    """Verify the fixed predecessor; callers may accept its method only before C."""
    handoff = configuration.handoff
    if handoff is None:
        raise ValueError("No accounting method predecessor is configured")
    cutover = handoff.cutover.compute_observed_at
    node_id = configuration.trace.node_id
    saved = UsageWindowRepository(db).get(handoff.snapshot_id)
    if saved is None:
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Preserved method prefix is missing", 503)
    original = saved.window
    if (
        saved.fingerprint != handoff.snapshot_fingerprint
        or original.configuration.fingerprint != handoff.predecessor_configuration_fingerprint
        or original.configuration.recording.fingerprint
        != handoff.predecessor_posting_configuration_fingerprint
        or original.configuration.recording.timing_fingerprint
        != handoff.predecessor_timing_fingerprint
        or original.configuration.handoff is not None
        or original.query.owner_id is not None
        or original.query.node_id != node_id
        or (original.query.start_at, original.query.end_at) != (handoff.prefix_start_at, cutover)
        or (original.configuration.trace.agent_id, original.configuration.trace.node_id)
        != (configuration.trace.agent_id, configuration.trace.node_id)
        or original.configuration.gpu_uuids != configuration.gpu_uuids
        or not original.source_prefix_complete
        or original.ledger != handoff.ledger
        or original.source.highest_committed_seq < handoff.cutover.seq
        or original.read_at > read_at
        or saved.created_at > read_at
        or ledger.node_id != node_id
        or ledger.revision < original.ledger.revision
        or (ledger.revision == original.ledger.revision and ledger != original.ledger)
    ):
        raise DomainError("CONFLICT", "Preserved method prefix differs from its fixed source", 409)
    fact = VegaUsageObservations(sessions).observation_in_transaction(
        db,
        UsageObservationQuery(
            agent_id=handoff.cutover.agent_id,
            node_id=handoff.cutover.node_id,
            message_id=handoff.cutover.message_id,
            expected_seq=handoff.cutover.seq,
        ),
    )
    if fact is None:
        from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
        from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository

        closures = AccountingClosureRepository(db)
        seal = closures.for_successor(configuration.fingerprint)
        if (
            seal is None
            or seal.successor != configuration
            or seal.predecessor != original.configuration
        ):
            raise DomainError(
                "CONFLICT", "Method handoff source observation is missing without a closure", 409
            )
        closures.require_position(seal, UsageTraceRepository(db).position(seal.predecessor.trace))
        closures.require_successor_position(
            seal, UsageTraceRepository(db).position(seal.successor.trace)
        )
    elif _reference(fact) != handoff.cutover:
        raise DomainError(
            "CONFLICT", "Method handoff source observation is missing or changed", 409
        )
    if original.identity_revision is not None:
        stable = NodeUserHistoryService(sessions).captures_stability_in_transaction(
            db,
            HistoricalMappingStabilityQuery(
                node_id=node_id,
                captures=(
                    HistoricalMappingCapture(
                        end_at=cutover, through_revision=original.identity_revision
                    ),
                ),
            ),
        )
        if not stable.unchanged:
            raise DomainError("CONFLICT", "Preserved identity history changed after capture", 409)
    repo = UsageLedgerRepository(db)
    repo.require_head(original.ledger, read_at=read_at)
    repo.require_head(ledger, read_at=read_at)
    changes = CapturedLedgerRepository(db)
    prefix = tuple(
        CapturedLedgerWindow(
            gpu_uuid=gpu,
            start_at=original.query.start_at,
            end_at=cutover,
            head=original.ledger,
        )
        for gpu in configuration.gpu_uuids
    )
    if changes.changed(node_id, configuration.gpu_uuids, prefix, ledger.revision):
        raise DomainError("CONFLICT", "Preserved usage changed after the handoff capture", 409)
    if cutover < read_at and changes.changed(
        node_id,
        configuration.gpu_uuids,
        tuple(
            CapturedLedgerWindow(
                gpu_uuid=gpu,
                start_at=cutover,
                end_at=read_at,
                head=UsageLedgerHead(node_id=node_id, revision=0, fingerprint=None),
            )
            for gpu in configuration.gpu_uuids
        ),
        original.ledger.revision,
    ):
        raise DomainError("CONFLICT", "Previous accounting extends beyond the handoff point", 409)
    return saved


def apply_method_handoff(
    db: Session,
    configuration: ProcessingCoverageConfiguration,
    query: UsageWindowQuery,
    cells: tuple[WindowCoverageCell, ...],
    ledger: UsageLedgerHead,
    read_at: datetime,
    *,
    sessions: sessionmaker[Session],
) -> tuple[WindowCoverageCell, ...]:
    """Load fixed facts, not caller totals; only the first crossing window needs this read."""
    handoff = configuration.handoff
    if handoff is None or query.start_at >= handoff.cutover.compute_observed_at:
        return cells
    cutover = handoff.cutover.compute_observed_at
    if query.start_at < handoff.prefix_start_at or query.node_id != configuration.trace.node_id:
        raise DomainError("CONFLICT", "Requested period precedes the preserved method prefix", 409)
    original = verified_method_predecessor(
        db, configuration, ledger, read_at, sessions=sessions
    ).window
    end = min(query.end_at, cutover)
    old = tuple(
        cell.model_copy(
            update={
                "start_at": max(query.start_at, cell.start_at),
                "end_at": min(end, cell.end_at),
            }
        )
        for cell in original.cells
        if cell.start_at < end and cell.end_at > query.start_at
    )
    new = tuple(
        cell.model_copy(update={"start_at": max(cell.start_at, cutover)})
        for cell in cells
        if cell.end_at > cutover
    )
    return tuple(sorted((*old, *new), key=lambda cell: (cell.gpu_uuid, cell.start_at)))
