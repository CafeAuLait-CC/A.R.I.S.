"""One day seal/progress row; batch authority cannot survive a transaction."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class CoverageDayRetirementRow(Base):
    __tablename__ = "usage_coverage_day_retirements"
    __table_args__ = (
        Index("ix_coverage_day_retirement_due", "state", "available_at"),
        CheckConstraint(
            "state IN ('ready','running','blocked','completed','failed') "
            "AND failures BETWEEN 0 AND 3 "
            "AND after_revision>=0 AND retired_fragments>=0 AND removed_bytes>=0 "
            "AND length(fingerprint)=64 AND length(canonical_seal) BETWEEN 1 AND 65536 "
            "AND length(canonical_cursor) BETWEEN 1 AND 8192 AND updated_at>=created_at "
            "AND ((state='running' AND transient_guard=1 AND canonical_batch IS NOT NULL) "
            "OR (state<>'running' AND transient_guard IS NULL AND canonical_batch IS NULL))",
            name="ck_coverage_day_retirement",
        ),
    )
    stream_id: Mapped[str] = mapped_column(
        ForeignKey("usage_coverage_streams.id"), primary_key=True
    )
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("usage_day_snapshot_provenance.snapshot_id"), unique=True
    )
    work_id: Mapped[str] = mapped_column(ForeignKey("usage_closed_ledger_work.work_id"))
    prefix_id: Mapped[str] = mapped_column(ForeignKey("usage_source_prefix_checkpoints.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_seal: Mapped[str] = mapped_column(Text)
    canonical_cursor: Mapped[str] = mapped_column(Text)
    after_revision: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_fragments: Mapped[int] = mapped_column(BigInteger, default=0)
    removed_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    state: Mapped[str] = mapped_column(String(16))
    failures: Mapped[int] = mapped_column(Integer, default=0)
    transient_guard: Mapped[int | None] = mapped_column(
        ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED")
    )
    canonical_batch: Mapped[str | None] = mapped_column(Text)
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
