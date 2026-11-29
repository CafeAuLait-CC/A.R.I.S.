"""Small immutable provenance/receipts; original snapshot keys remain in place."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class DaySnapshotProvenanceRow(Base):
    __tablename__ = "usage_day_snapshot_provenance"
    __table_args__ = (
        CheckConstraint(
            "length(snapshot_fingerprint)=64 AND length(rollup_fingerprint)=64 "
            "AND length(fingerprint)=64 AND length(canonical_provenance)>0 "
            "AND length(canonical_provenance)<=65536",
            name="ck_day_provenance_documents",
        ),
    )
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("usage_window_snapshots.id"),
        ForeignKey("usage_daily_rollups.snapshot_id"),
        primary_key=True,
    )
    node_id: Mapped[str] = mapped_column(String(128))
    snapshot_fingerprint: Mapped[str] = mapped_column(String(64))
    rollup_fingerprint: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_provenance: Mapped[str] = mapped_column(Text)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DayDetailRetirementRow(Base):
    __tablename__ = "usage_day_detail_retirements"
    __table_args__ = (
        CheckConstraint(
            "length(snapshot_fingerprint)=64 AND length(rollup_fingerprint)=64 "
            "AND length(provenance_fingerprint)=64 AND length(request_fingerprint)=64 "
            "AND length(fingerprint)=64 AND length(canonical_request)>0 "
            "AND length(canonical_request)<=4096 AND length(canonical_receipt)>0 "
            "AND length(canonical_receipt)<=8192 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_day_detail_retirement_documents",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("usage_day_snapshot_provenance.snapshot_id"),
        unique=True,
    )
    work_id: Mapped[str] = mapped_column(ForeignKey("usage_week_retention_work.id"))
    lease_token: Mapped[str] = mapped_column(String(36))
    node_id: Mapped[str] = mapped_column(String(128))
    snapshot_fingerprint: Mapped[str] = mapped_column(String(64))
    rollup_fingerprint: Mapped[str] = mapped_column(String(64))
    provenance_fingerprint: Mapped[str] = mapped_column(String(64))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_request: Mapped[str] = mapped_column(Text)
    canonical_receipt: Mapped[str] = mapped_column(Text)
    canonical_tombstone: Mapped[str] = mapped_column(Text)
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
