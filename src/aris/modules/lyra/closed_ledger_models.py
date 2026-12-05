"""One current boundary per node, one bounded work/receipt per closed week."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class ClosedLedgerTransactionGuardRow(Base):
    """Always empty: a deferred FK makes a running deletion impossible to commit."""

    __tablename__ = "usage_closed_ledger_guard"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class ClosedLedgerWorkRow(Base):
    __tablename__ = "usage_closed_ledger_work"
    __table_args__ = (
        CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "failures>=0 AND failures<=3 AND retired_entries>=0 AND retired_operations>=0 "
            "AND retired_segments>=0 AND through_revision>=0 AND "
            "length(proof_fingerprint)=64 AND length(canonical_proof)>0 AND "
            "length(canonical_proof)<=16384 AND updated_at>=created_at AND "
            "((state='running' AND transient_guard=1) OR "
            "(state<>'running' AND transient_guard IS NULL))",
            name="ck_closed_ledger_work",
        ),
    )
    work_id: Mapped[str] = mapped_column(
        ForeignKey("usage_week_retention_work.id"), primary_key=True
    )
    transient_guard: Mapped[int | None] = mapped_column(
        ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED"),
        nullable=True,
    )
    node_id: Mapped[str] = mapped_column(String(128), index=True)
    state: Mapped[str] = mapped_column(String(16))
    proof_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_proof: Mapped[str] = mapped_column(Text)
    source_proof_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_source_proof: Mapped[str] = mapped_column(Text)
    covered_since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    protected_since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    prior_work_id: Mapped[str | None] = mapped_column(
        ForeignKey("usage_closed_ledger_work.work_id"), nullable=True
    )
    prior_receipt_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receipt_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sealed_before: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    through_revision: Mapped[int] = mapped_column(BigInteger, default=0)
    recording_revision: Mapped[int] = mapped_column(BigInteger, default=0)
    failures: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_entries: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_operations: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_segments: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)


class ClosedLedgerBoundaryRow(Base):
    __tablename__ = "usage_closed_ledger_boundaries"
    __table_args__ = (
        CheckConstraint(
            "revision>0 AND length(fingerprint)=64 AND length(canonical_boundary)>0 "
            "AND length(canonical_boundary)<=8192",
            name="ck_closed_ledger_boundary",
        ),
    )
    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("usage_closed_ledger_work.work_id"))
    segment_id: Mapped[str] = mapped_column(ForeignKey("usage_ledger_segments.id"), unique=True)
    revision: Mapped[int] = mapped_column(BigInteger)
    sealed_before: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_boundary: Mapped[str] = mapped_column(Text)
    canonical_marker: Mapped[str] = mapped_column(Text)


class ClosedLedgerTriggerSourceRow(Base):
    """Bounded migration metadata for restoring unchanged original trigger definitions."""

    __tablename__ = "usage_closed_ledger_trigger_sources"
    table_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    trigger_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    canonical_definition: Mapped[str] = mapped_column(Text)
    wrapper_name: Mapped[str | None] = mapped_column(String(128), nullable=True)


class ClosedLedgerDeletionRow(Base):
    """Transaction-local exact deletion authority; no row may survive a completed batch."""

    __tablename__ = "usage_closed_ledger_deletions"
    work_id: Mapped[str] = mapped_column(
        ForeignKey("usage_closed_ledger_work.work_id"), primary_key=True
    )
    table_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    row_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
