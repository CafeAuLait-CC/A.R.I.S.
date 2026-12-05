"""Immutable day aggregate successors and bounded maintenance progress."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class DailyAggregateRetirementRow(Base):
    __tablename__ = "usage_daily_aggregate_retirements"
    __table_args__ = (
        CheckConstraint(
            "length(source_summary_fingerprint)=64 AND length(aggregate_fingerprint)=64 "
            "AND length(fingerprint)=64 AND original_body_bytes>0 AND "
            "length(canonical_aggregate)>0 AND length(canonical_aggregate)<=262144 AND "
            "length(canonical_receipt)>0 AND length(canonical_receipt)<=4096 AND "
            "length(canonical_tombstone)>0 AND length(canonical_tombstone)<=1024",
            name="ck_daily_aggregate_retirement_content",
        ),
    )
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("usage_daily_rollups.snapshot_id"), primary_key=True
    )
    work_id: Mapped[str] = mapped_column(ForeignKey("usage_week_retention_work.id"))
    source_summary_fingerprint: Mapped[str] = mapped_column(String(64))
    aggregate_fingerprint: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    original_body_bytes: Mapped[int] = mapped_column(BigInteger)
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    canonical_aggregate: Mapped[str] = mapped_column(Text)
    canonical_receipt: Mapped[str] = mapped_column(Text)
    canonical_tombstone: Mapped[str] = mapped_column(Text)


class DailyAggregateWorkRow(Base):
    __tablename__ = "usage_daily_aggregate_work"
    __table_args__ = (
        Index("ix_daily_aggregate_work_due", "state", "available_at"),
        CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND "
            "failures<=3 AND retired_count>=0 AND length(scope_fingerprint)=64 AND "
            "updated_at>=created_at AND ((state IN ('waiting','failed') AND reason IS NOT NULL) "
            "OR (state IN ('ready','completed') AND reason IS NULL)) AND ((state IN "
            "('ready','waiting') AND available_at IS NOT NULL) OR (state IN "
            "('completed','failed') AND available_at IS NULL))",
            name="ck_daily_aggregate_work_state",
        ),
    )
    work_id: Mapped[str] = mapped_column(
        ForeignKey("usage_week_retention_work.id"), primary_key=True
    )
    scope_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_scope: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16))
    failures: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_count: Mapped[int] = mapped_column(BigInteger, default=0)
    net_removed_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
