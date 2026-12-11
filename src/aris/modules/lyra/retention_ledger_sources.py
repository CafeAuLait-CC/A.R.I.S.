"""Compare the selected reporting days with later entries before retiring their inputs."""

from collections.abc import Mapping
from datetime import date
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.captured_ledger_repo import CapturedLedgerRepository
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerWindow
from aris.modules.lyra.closed_ledger_repo import ClosedLedgerRepository
from aris.modules.lyra.closed_ledger_schemas import expired_ledger_detail
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.window_schemas import UsageWindowQuery


class SelectedDayLedger(Protocol):
    @property
    def query(self) -> UsageWindowQuery: ...

    @property
    def ledger(self) -> UsageLedgerHead: ...

    @property
    def gpu_uuids(self) -> tuple[str, ...]: ...


def changed_retention_days(
    db: Session,
    node_id: str,
    selected_days: Mapping[date, SelectedDayLedger],
    *,
    freeze_ledger: bool = False,
) -> tuple[date, ...]:
    """Read the current head once and check only the GPUs and intervals of these fixed days."""
    if len(selected_days) > 7:
        raise ValueError("Expected at most seven selected reporting days")
    if not selected_days:
        return ()
    ledger = UsageLedgerRepository(db)
    if freeze_ledger:
        # Writers take the node lock. The retirement caller already holds the archive
        # lock and keeps both until the selected packets or detail have been retired.
        ledger.lock("node", node_id, timeout_ms=None)
    head = ledger.head(node_id)
    closed = ClosedLedgerRepository(db).boundary(node_id)
    open_heads: list[UsageLedgerHead] = []
    days: list[date] = []
    windows: list[CapturedLedgerWindow] = []
    for day, source in sorted(selected_days.items()):
        query, anchor = source.query, source.ledger
        if (
            query.node_id != node_id
            or query.owner_id is not None
            or query.start_at.astimezone(ZoneInfo(query.timezone)).date() != day
            or not 1 <= len(source.gpu_uuids) <= 128
            or anchor.node_id != node_id
            or anchor.revision > head.revision
            or (anchor.revision == head.revision and anchor != head)
        ):
            raise DomainError(
                "CONFLICT", "Selected reporting day has a different ledger source", 409
            )
        if anchor == head:
            continue
        # The day fingerprint binds the original head. When that head predates a
        # closed prefix, its removed rows all end by sealed_before. A later day
        # therefore still has every overlapping row even though the head row is gone.
        predates_closed = closed is not None and anchor.revision < closed.segment.head.revision
        if predates_closed and closed is not None and query.start_at < closed.sealed_before:
            raise DomainError(
                "USAGE_DETAIL_EXPIRED", "Selected day overlaps a closed ledger prefix", 410
            )
        if not predates_closed and anchor.revision:
            if closed is not None and anchor.revision == closed.segment.head.revision:
                if anchor != closed.segment.head:
                    raise expired_ledger_detail()
            else:
                open_heads.append(anchor)
        for gpu in source.gpu_uuids:
            windows.append(
                CapturedLedgerWindow(
                    gpu_uuid=gpu, start_at=query.start_at, end_at=query.end_at, head=anchor
                )
            )
            days.append(day)
    ledger.require_open_day_heads(node_id, tuple(open_heads))
    positions = CapturedLedgerRepository(db).changed_windows(node_id, tuple(windows), head.revision)
    return tuple(sorted({days[index] for index in positions}))
