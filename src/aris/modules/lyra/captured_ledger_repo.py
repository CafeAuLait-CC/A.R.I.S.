"""Bounded indexed absence checks, without decoding packets or a ledger prefix."""

from collections.abc import Iterator

from sqlalchemy import (
    BigInteger,
    DateTime,
    Integer,
    String,
    and_,
    column,
    literal,
    select,
    union_all,
    values,
)
from sqlalchemy.orm import Session
from sqlalchemy.sql import FromClause

from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerWindow
from aris.modules.lyra.models import UsageLedgerEntryRow


class CapturedLedgerRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def _ranges(
        self, windows: tuple[CapturedLedgerWindow, ...], through_revision: int
    ) -> Iterator[tuple[FromClause, int]]:
        pending = tuple(
            (index, window)
            for index, window in enumerate(windows)
            if window.head.revision < through_revision
        )
        # PostgreSQL avoids planning one SELECT per window. Keep SQLite within
        # its compound SELECT and bind limits, including the optional 128 GPUs.
        postgres = self.db.get_bind().dialect.name == "postgresql"
        batch = 512 if postgres else 128
        for offset in range(0, len(pending), batch):
            group = pending[offset : offset + batch]
            # Bound the node/revision index scan as well as matching each
            # window's own (possibly later) revision in the join.
            earliest = min(w.head.revision for _, w in group)
            if postgres:
                yield (
                    values(
                        column("position", Integer),
                        column("start_at", DateTime(timezone=True)),
                        column("end_at", DateTime(timezone=True)),
                        column("revision", BigInteger),
                        column("gpu_uuid", String),
                        name="capture_ranges",
                    ).data(
                        [(i, w.start_at, w.end_at, w.head.revision, w.gpu_uuid) for i, w in group]
                    ),
                    earliest,
                )
                continue
            yield (
                union_all(
                    *(
                        select(
                            literal(index).label("position"),
                            literal(window.start_at, DateTime(timezone=True)).label("start_at"),
                            literal(window.end_at, DateTime(timezone=True)).label("end_at"),
                            literal(window.head.revision, BigInteger).label("revision"),
                            literal(window.gpu_uuid).label("gpu_uuid"),
                        )
                        for index, window in group
                    )
                ).subquery(),
                earliest,
            )

    def changed(
        self,
        node_id: str,
        gpu_uuids: tuple[str, ...],
        windows: tuple[CapturedLedgerWindow, ...],
        through_revision: int,
    ) -> bool:
        if len(windows) > 32768 or not 1 <= len(gpu_uuids) <= 128:
            raise ValueError("Ledger capture checks require bounded explicit source scopes")
        row = UsageLedgerEntryRow
        for ranges, earliest in self._ranges(windows, through_revision):
            found = self.db.scalar(
                # Test existence using the covered revision, without loading an entry ID.
                select(row.revision)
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
                    row.revision > earliest,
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
        changed: set[int] = set()
        row = UsageLedgerEntryRow
        for ranges, earliest in self._ranges(windows, through_revision):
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
                    .where(
                        row.node_id == node_id,
                        row.revision > earliest,
                        row.revision <= through_revision,
                    )
                )
            )
        return frozenset(changed)
