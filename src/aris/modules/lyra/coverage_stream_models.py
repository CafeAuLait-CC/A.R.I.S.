from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class CoverageStreamRow(Base):
    __tablename__ = "usage_coverage_streams"
    __table_args__ = (
        Index("ix_usage_stream_source", "node_id", "consumer_id", "start_at"),
        CheckConstraint("revision>=0 AND end_at>start_at", name="ck_usage_stream_range"),
        CheckConstraint(
            "(revision=0 AND last_step_id IS NULL) OR (revision>0 AND last_step_id IS NOT NULL)",
            name="ck_usage_stream_cursor",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_plan)>0 AND length(canonical_plan)<=32768",
            name="ck_usage_stream_size",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("domain_events.event_id"), unique=True)
    node_id: Mapped[str] = mapped_column(String(128))
    consumer_id: Mapped[str] = mapped_column(String(128))
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_plan: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger)
    last_step_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class CoverageStreamStepRow(Base):
    __tablename__ = "usage_coverage_stream_steps"
    __table_args__ = (
        Index("ix_usage_stream_step_revision", "stream_id", "revision", unique=True),
        CheckConstraint("revision>0", name="ck_usage_stream_step_revision"),
        CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_step)>0 "
            "AND length(canonical_step)<=131072",
            name="ck_usage_stream_step_size",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    stream_id: Mapped[str] = mapped_column(ForeignKey("usage_coverage_streams.id"))
    event_id: Mapped[str] = mapped_column(ForeignKey("domain_events.event_id"), unique=True)
    revision: Mapped[int] = mapped_column(BigInteger)
    fragment_id: Mapped[str | None] = mapped_column(
        ForeignKey("usage_coverage_fragments.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_step: Mapped[str] = mapped_column(Text)
