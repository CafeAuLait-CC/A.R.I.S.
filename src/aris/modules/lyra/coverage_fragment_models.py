"""Compact immutable source-window results, separate from final daily reports."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class CoverageFragmentRow(Base):
    __tablename__ = "usage_coverage_fragments"
    __table_args__ = (
        Index("ix_usage_fragment_source", "consumer_id", "source_revision", "start_at"),
        CheckConstraint(
            "source_revision>0 AND ledger_revision>=0 AND end_at>start_at",
            name="ck_usage_fragment_range",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(configuration_fingerprint)=64 "
            "AND length(canonical_fragment)>0 AND length(canonical_fragment)<=4194304",
            name="ck_usage_fragment_size",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("domain_events.event_id"), unique=True)
    consumer_id: Mapped[str] = mapped_column(String(128))
    node_id: Mapped[str] = mapped_column(String(128))
    configuration_fingerprint: Mapped[str] = mapped_column(String(64))
    source_revision: Mapped[int] = mapped_column(BigInteger)
    ledger_revision: Mapped[int] = mapped_column(BigInteger)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_fragment: Mapped[str] = mapped_column(Text)
