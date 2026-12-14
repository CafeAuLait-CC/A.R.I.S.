"""Private durable subscription cursors and bounded read-execution leases."""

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
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class ReadSubscriptionRow(Base):
    __tablename__ = "read_workflow_subscriptions"
    __table_args__ = (
        Index("ix_read_subscription_owner", "namespace", "owner_id", "created_at", "id"),
        UniqueConstraint("command_id", name="uq_read_subscription_command"),
        CheckConstraint(
            "state IN ('active','stopped','paused','completed')", name="ck_read_subscription_state"
        ),
        CheckConstraint(
            "version>=1 AND next_ordinal>=0 AND skipped>=0 AND updated_at>=created_at",
            name="ck_read_subscription_progress",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_request)>0 "
            "AND length(canonical_request)<=32768 AND length(name)>0 AND length(name)<=96",
            name="ck_read_subscription_body",
        ),
        CheckConstraint(
            "(state='active' AND next_due_at IS NOT NULL) OR "
            "(state<>'active' AND next_due_at IS NULL)",
            name="ck_read_subscription_deadline",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    command_id: Mapped[str] = mapped_column(ForeignKey("commands.id"))
    name: Mapped[str] = mapped_column(String(96))
    canonical_request: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64))
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_ordinal: Mapped[int] = mapped_column(BigInteger)
    skipped: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReadSubscriptionRunRow(Base):
    __tablename__ = "read_workflow_subscription_runs"
    __table_args__ = (
        UniqueConstraint("subscription_id", "ordinal", name="uq_read_subscription_occurrence"),
        UniqueConstraint("notice_event_id", name="uq_read_subscription_notice"),
        Index("ix_read_subscription_run_due", "state", "available_at", "lease_expires_at", "id"),
        Index("ix_read_subscription_run_history", "subscription_id", "ordinal"),
        CheckConstraint(
            "state IN ('pending','running','retry','ready','unavailable','cancelled','skipped')",
            name="ck_read_subscription_run_state",
        ),
        CheckConstraint(
            "ordinal>=0 AND version>=1 AND attempts>=0 AND attempts<=3 "
            "AND updated_at>=created_at AND available_at>=created_at",
            name="ck_read_subscription_run_progress",
        ),
        CheckConstraint(
            "length(definition_fingerprint)=64 "
            "AND ((canonical_result IS NULL AND result_fingerprint IS NULL) OR "
            "(canonical_result IS NOT NULL AND result_fingerprint IS NOT NULL "
            "AND length(canonical_result)>0 AND length(canonical_result)<=16384 "
            "AND length(result_fingerprint)=64))",
            name="ck_read_subscription_run_body",
        ),
        CheckConstraint(
            "(state='ready' AND canonical_result IS NOT NULL AND read_at IS NOT NULL "
            "AND notice_event_id IS NOT NULL) OR (state<>'ready' AND canonical_result IS NULL "
            "AND result_fingerprint IS NULL AND read_at IS NULL AND notice_event_id IS NULL)",
            name="ck_read_subscription_run_ready",
        ),
        CheckConstraint(
            "(state='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
            "(state<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_read_subscription_run_lease",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    subscription_id: Mapped[str] = mapped_column(ForeignKey("read_workflow_subscriptions.id"))
    ordinal: Mapped[int] = mapped_column(BigInteger)
    definition_fingerprint: Mapped[str] = mapped_column(String(64))
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    canonical_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notice_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
