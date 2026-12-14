"""One immutable closure for a specifically replaced accounting consumer."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class AccountingHandoffClosureRow(Base):
    __tablename__ = "usage_accounting_source_closures"
    __table_args__ = (
        Index("ix_accounting_closure_posting", "node_id", "posting_fingerprint"),
        CheckConstraint(
            "length(predecessor_fingerprint)=64 AND length(successor_fingerprint)=64 "
            "AND length(posting_fingerprint)=64 AND length(fingerprint)=64 AND cutover_seq>0",
            name="ck_accounting_closure_source",
        ),
        CheckConstraint(
            "cutover_at<closed_before AND closed_before<=created_at "
            "AND length(canonical_closure)>0 AND length(canonical_closure)<=524288",
            name="ck_accounting_closure_body",
        ),
    )
    consumer_id: Mapped[str] = mapped_column(
        ForeignKey("usage_trace_cursors.consumer_id"), primary_key=True
    )
    node_id: Mapped[str] = mapped_column(String(128))
    successor_consumer_id: Mapped[str] = mapped_column(
        ForeignKey("usage_trace_cursors.consumer_id"), unique=True
    )
    predecessor_fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    posting_fingerprint: Mapped[str] = mapped_column(String(64))
    successor_fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    position_record_id: Mapped[str] = mapped_column(ForeignKey("usage_trace_records.id"))
    prefix_snapshot_id: Mapped[str] = mapped_column(ForeignKey("usage_window_snapshots.id"))
    stream_id: Mapped[str | None] = mapped_column(
        ForeignKey("usage_coverage_streams.id"), unique=True
    )
    cutover_seq: Mapped[int] = mapped_column(BigInteger)
    cutover_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_before: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    event_id: Mapped[str] = mapped_column(ForeignKey("domain_events.event_id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    canonical_closure: Mapped[str] = mapped_column(Text)
