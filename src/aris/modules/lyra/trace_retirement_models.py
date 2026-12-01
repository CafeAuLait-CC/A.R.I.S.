"""Small progress and immutable provenance for old trace body retirement."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class TraceRetirementRow(Base):
    __tablename__ = "usage_trace_retirements"
    __table_args__ = (
        CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_receipt)>0 "
            "AND length(canonical_receipt)<=270336 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_trace_retirement_documents",
        ),
    )
    record_id: Mapped[str] = mapped_column(ForeignKey("usage_trace_records.id"), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), unique=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("usage_week_retention_work.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_receipt: Mapped[str] = mapped_column(Text)
    canonical_tombstone: Mapped[str] = mapped_column(Text)
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TraceRetirementWorkRow(Base):
    __tablename__ = "usage_trace_retirement_work"
    __table_args__ = (
        Index("ix_trace_retirement_due", "state", "available_at"),
        CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND failures<=3 "
            "AND retired_count>=0 AND removed_bytes>=0 AND skipped_count>=0 "
            "AND length(scope_fingerprint)=64 AND updated_at>=created_at "
            "AND (after_revision IS NULL OR after_revision>=1) "
            "AND ((after_revision IS NULL AND after_id IS NULL) OR "
            "(after_revision IS NOT NULL AND after_id IS NOT NULL)) "
            "AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR "
            "(state IN ('ready','completed') AND reason IS NULL)) "
            "AND ((state IN ('ready','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_trace_retirement_work_state",
        ),
    )
    work_id: Mapped[str] = mapped_column(
        ForeignKey("usage_week_retention_work.id"), primary_key=True
    )
    scope_fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    failures: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_count: Mapped[int] = mapped_column(BigInteger, default=0)
    removed_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    skipped_count: Mapped[int] = mapped_column(BigInteger, default=0)
    after_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    after_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
