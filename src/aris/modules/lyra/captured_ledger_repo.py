"""Bounded indexed absence checks, without decoding packets or a ledger prefix."""

from sqlalchemy import BigInteger, DateTime, and_, literal, select, union_all
from sqlalchemy.orm import Session

from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerWindow
from aris.modules.lyra.models import UsageLedgerEntryRow


class CapturedLedgerRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def changed(
        self,
        node_id: str,
        gpu_uuids: tuple[str, ...],
        windows: tuple[CapturedLedgerWindow, ...],
        through_revision: int,
    ) -> bool:
        if len(windows) > 32768 or not 1 <= len(gpu_uuids) <= 128:
            raise ValueError("Ledger capture checks require bounded explicit source scopes")
        pending = tuple(window for window in windows if window.head.revision < through_revision)
        row = UsageLedgerEntryRow
        # 128 ranges fit SQLite's compound-select and parameter limits as well
        # as PostgreSQL. This is one indexed join per batch, not one per capture.
        for offset in range(0, len(pending), 128):
            ranges = union_all(
                *(
                    select(
                        literal(window.start_at, DateTime(timezone=True)).label("start_at"),
                        literal(window.end_at, DateTime(timezone=True)).label("end_at"),
                        literal(window.head.revision, BigInteger).label("revision"),
                        literal(window.gpu_uuid).label("gpu_uuid"),
                    )
                    for window in pending[offset : offset + 128]
                )
            ).subquery()
            found = self.db.scalar(
                select(row.id)
                .join(
                    ranges,
                    and_(
                        row.start_at < ranges.c.end_at,
                        row.end_at > ranges.c.start_at,
                        row.revision > ranges.c.revision,
                        row.gpu_uuid == ranges.c.gpu_uuid,
                    ),
                )
                .where(
                    row.node_id == node_id,
                    row.gpu_uuid.in_(gpu_uuids),
                    row.revision <= through_revision,
                )
                .limit(1)
            )
            if found is not None:
                return True
        return False

    def changed_windows(
        self, node_id: str, windows: tuple[CapturedLedgerWindow, ...], through_revision: int
    ) -> frozenset[int]:
        if len(windows) > 32768:
            raise ValueError("Ledger change selection exceeds its bounded captures")
        pending = tuple(
            (index, row)
            for index, row in enumerate(windows)
            if row.head.revision < through_revision
        )
        changed: set[int] = set()
        row = UsageLedgerEntryRow
        for offset in range(0, len(pending), 128):
            ranges = union_all(
                *(
                    select(
                        literal(index).label("position"),
                        literal(window.start_at, DateTime(timezone=True)).label("start_at"),
                        literal(window.end_at, DateTime(timezone=True)).label("end_at"),
                        literal(window.head.revision, BigInteger).label("revision"),
                        literal(window.gpu_uuid).label("gpu_uuid"),
                    )
                    for index, window in pending[offset : offset + 128]
                )
            ).subquery()
            changed.update(
                self.db.scalars(
                    select(ranges.c.position)
                    .distinct()
                    .join(
                        row,
                        and_(
                            row.start_at < ranges.c.end_at,
                            row.end_at > ranges.c.start_at,
                            row.revision > ranges.c.revision,
                            row.gpu_uuid == ranges.c.gpu_uuid,
                        ),
                    )
                    .where(row.node_id == node_id, row.revision <= through_revision)
                )
            )
        return frozenset(changed)
