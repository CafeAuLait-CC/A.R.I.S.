"""Check reporting sources within the caller's fixed, read-only transaction."""

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.captured_ledger_repo import CapturedLedgerRepository
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck, CapturedLedgerWindow
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery


class _Captures(IntervalContract):
    windows: tuple[CapturedLedgerWindow, ...]


def check_captured_ledger(
    db: Session,
    query: UsageWindowQuery,
    config: ProcessingCoverageConfiguration,
    anchor: UsageLedgerHead,
    windows: tuple[CapturedLedgerWindow, ...],
    *,
    through: UsageLedgerHead | None = None,
) -> CapturedLedgerCheck:
    if (
        query.node_id != config.trace.node_id
        or anchor.node_id != query.node_id
        or any(
            window.head.node_id != query.node_id
            or window.gpu_uuid not in config.gpu_uuids
            or not query.start_at <= window.start_at < window.end_at <= query.end_at
            for window in windows
        )
    ):
        raise DomainError("CONFLICT", "Captured ledger scopes differ", 409)
    if len(windows) > 32768:
        raise DomainError("USAGE_REPORT_TOO_LARGE", "Split the captured ledger check", 503)
    ledger = UsageLedgerRepository(db)
    committed = ledger.head(query.node_id)
    head = through or committed
    if (
        head.node_id != query.node_id
        or head.revision > committed.revision
        or (head.revision == committed.revision and head != committed)
    ):
        raise DomainError("CONFLICT", "Captured ledger boundary is not committed", 409)
    if 0 < head.revision < committed.revision:
        original_head = ledger.revision(query.node_id, head.revision)
        if original_head is None or original_head.fingerprint != head.fingerprint:
            raise DomainError("CONFLICT", "Captured ledger boundary has different content", 409)
    if any(
        source.revision > head.revision or (source.revision == head.revision and source != head)
        for source in (anchor, *(window.head for window in windows))
    ):
        raise DomainError("CONFLICT", "Captured ledger heads exceed the committed source", 409)
    if 0 < anchor.revision < head.revision:
        original = ledger.revision(query.node_id, anchor.revision)
        if original is None or original.fingerprint != anchor.fingerprint:
            raise DomainError("CONFLICT", "Captured ledger anchor is not committed", 409)
    repo = CapturedLedgerRepository(db)
    sources_unchanged = not repo.changed(query.node_id, config.gpu_uuids, windows, head.revision)
    anchor_unchanged = not repo.changed(
        query.node_id,
        config.gpu_uuids,
        tuple(
            CapturedLedgerWindow(
                gpu_uuid=gpu, start_at=query.start_at, end_at=query.end_at, head=anchor
            )
            for gpu in config.gpu_uuids
        ),
        head.revision,
    )
    draft = CapturedLedgerCheck.model_construct(
        node_id=query.node_id,
        start_at=query.start_at,
        end_at=query.end_at,
        configuration_fingerprint=config.fingerprint,
        captures_fingerprint=trace_fingerprint(
            "captured_ledger_windows", canonical_trace(_Captures(windows=windows))
        ),
        captures=len(windows),
        anchor=anchor,
        checked_through=head,
        sources_unchanged=sources_unchanged,
        anchor_unchanged=anchor_unchanged,
        fingerprint="0" * 64,
    )
    return CapturedLedgerCheck.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
