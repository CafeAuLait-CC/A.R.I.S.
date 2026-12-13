"""Independent nonresident-position work; the original named phase stays immutable."""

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


class EmptyTracePositionWorkRow(Base):
    __tablename__ = "usage_empty_trace_position_work"
    __table_args__ = (
        Index("ix_empty_trace_position_work_due", "state", "available_at"),
        CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "failures BETWEEN 0 AND 3 AND after_revision>=0 AND retired_count>=0 AND "
            "removed_bytes>=0 AND length(scope_fingerprint)=64 AND "
            "length(closed_receipt_fingerprint)=64 AND length(canonical_scope)>0 AND "
            "length(canonical_scope)<=8192 AND updated_at>=created_at AND "
            "((state='running' AND transient_guard=1) OR (state<>'running' AND "
            "transient_guard IS NULL)) AND "
            "((state IN ('ready','running','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_empty_trace_position_work",
        ),
    )
    work_id: Mapped[str] = mapped_column(
        ForeignKey("usage_week_retention_work.id"),
        ForeignKey("usage_closed_ledger_work.work_id"),
        primary_key=True,
    )
    transient_guard: Mapped[int | None] = mapped_column(
        ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED"),
        nullable=True,
    )
    scope_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_scope: Mapped[str] = mapped_column(Text)
    closed_receipt_fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    failures: Mapped[int] = mapped_column(Integer, default=0)
    after_revision: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_count: Mapped[int] = mapped_column(BigInteger, default=0)
    removed_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class EmptyPositionGuardSourceRow(Base):
    """Only migration rollback definitions, never a source disposal authority."""

    __tablename__ = "usage_empty_position_guard_sources"
    guard_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    definition: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint(
            "length(definition)>0 AND length(definition)<=262144",
            name="ck_empty_position_guard_source",
        ),
    )
