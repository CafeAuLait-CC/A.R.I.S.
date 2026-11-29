"""Private inbox, conversation binding and immutable reply delivery state."""

from datetime import datetime

from sqlalchemy import (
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


class DirectConversation(Base):
    __tablename__ = "slack_direct_conversations"
    __table_args__ = (
        UniqueConstraint(
            "team_id", "user_id", "channel_id", "thread_ts", name="uq_slack_direct_scope"
        ),
        CheckConstraint("version>0", name="ck_slack_direct_version"),
        CheckConstraint("purpose IN ('resources','chat')", name="ck_slack_direct_purpose"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[str] = mapped_column(String(128))
    owner_id: Mapped[str] = mapped_column(String(36))
    channel_id: Mapped[str] = mapped_column(String(128))
    thread_ts: Mapped[str] = mapped_column(String(64))
    connection_id: Mapped[str | None] = mapped_column(String(36))
    conversation_id: Mapped[str | None] = mapped_column(String(36))
    purpose: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DirectInput(Base):
    __tablename__ = "slack_direct_inputs"
    __table_args__ = (
        UniqueConstraint("team_id", "external_id", name="uq_slack_direct_input"),
        CheckConstraint(
            "state IN ('queued','waiting_model','prepared','finished')",
            name="ck_slack_direct_input_state",
        ),
        CheckConstraint(
            "length(payload)<=16384 AND length(model_request)<=16384",
            name="ck_slack_direct_input_size",
        ),
        Index("ix_slack_direct_input_due", "state", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    binding_id: Mapped[str] = mapped_column(ForeignKey("slack_direct_conversations.id"))
    team_id: Mapped[str] = mapped_column(String(128))
    external_id: Mapped[str] = mapped_column(String(192))
    fingerprint: Mapped[str] = mapped_column(String(64))
    payload: Mapped[str] = mapped_column(Text)
    model_request: Mapped[str] = mapped_column(Text)
    run_id: Mapped[str | None] = mapped_column(String(36))
    state: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DirectOutput(Base):
    __tablename__ = "slack_direct_outputs"
    __table_args__ = (
        UniqueConstraint("input_id", "kind", name="uq_slack_direct_output"),
        CheckConstraint(
            "state IN ('ready','sending','delivered','failed','uncertain')",
            name="ck_slack_direct_output_state",
        ),
        CheckConstraint(
            "length(body)>0 AND length(body)<=98304", name="ck_slack_direct_output_body"
        ),
        CheckConstraint("attempts>=0 AND attempts<=5", name="ck_slack_direct_output_attempts"),
        Index("ix_slack_direct_output_due", "state", "available_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    input_id: Mapped[str] = mapped_column(ForeignKey("slack_direct_inputs.id"))
    kind: Mapped[str] = mapped_column(String(24))
    body: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(Integer)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    message_ts: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
