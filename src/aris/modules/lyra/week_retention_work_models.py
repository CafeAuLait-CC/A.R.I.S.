"""Small durable maintenance cursors; no copied telemetry or per-retry history."""

from datetime import date, datetime

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class WeekRetentionWorkRow(Base):
    __tablename__ = "usage_week_retention_work"
    __table_args__ = (
        Index("ix_week_retention_work_due", "state", "available_at"),
        Index("ix_week_retention_work_plan_week", "plan_id", "week", unique=True),
        CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') "
            "AND stage IN ('verify','proofs','payloads','receipts','done','details')",
            name="ck_week_retention_work_state",
        ),
        CheckConstraint(
            "attempts>=0 AND attempts<=2147483647 "
            "AND consecutive_failures>=0 AND consecutive_failures<=3 "
            "AND updated_at>=created_at",
            name="ck_week_retention_work_bounds",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_request)<=4096 "
            "AND length(canonical_request)>0 AND length(canonical_detail)<=4096",
            name="ck_week_retention_work_documents",
        ),
        CheckConstraint(
            "((state='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND available_at IS NOT NULL AND available_at=lease_expires_at AND "
            "lease_expires_at>updated_at) OR "
            "(state<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL))",
            name="ck_week_retention_work_lease",
        ),
        CheckConstraint(
            "((state IN ('completed','failed') AND available_at IS NULL) OR "
            "(state IN ('ready','running','waiting') AND available_at IS NOT NULL"
            " AND available_at>=created_at)) "
            "AND ((state='completed' AND stage='done') OR "
            "(state<>'completed' AND stage<>'done')) "
            "AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR "
            "(state IN ('ready','running','completed') AND reason IS NULL))",
            name="ck_week_retention_work_outcome",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(36))
    week: Mapped[date] = mapped_column(Date)
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_request: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(BigInteger, default=0)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    canonical_detail: Mapped[str] = mapped_column(Text)
