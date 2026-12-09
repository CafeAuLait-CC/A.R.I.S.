from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from aris.core.db import Base


class Node(Base):
    __tablename__ = "nodes"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(128), unique=True)
    hostname: Mapped[str] = mapped_column(String(256))
    agent_version: Mapped[str] = mapped_column(String(64))
    last_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # observed_at/received_at are liveness; GPU facts have independent freshness.
    telemetry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    telemetry_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    telemetry_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    collector_status: Mapped[Literal["ok", "error", "unknown"]] = mapped_column(
        String(16), server_default="unknown"
    )
    collector_health_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    collector_health_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NodeResource(Base):
    __tablename__ = "node_resources"
    node_id: Mapped[str] = mapped_column(ForeignKey("nodes.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger)
    last_seq: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observation: Mapped[dict[str, Any]] = mapped_column(JSON)


class GpuDevice(Base):
    __tablename__ = "gpu_devices"
    gpu_uuid: Mapped[str] = mapped_column(String(128), primary_key=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("nodes.id"), index=True)
    index: Mapped[int] = mapped_column(Integer)
    model: Mapped[str] = mapped_column(String(256))
    memory_total_mib: Mapped[int] = mapped_column(Integer)
    memory_used_mib: Mapped[int] = mapped_column(Integer)
    utilization_percent: Mapped[int] = mapped_column(Integer)
    temperature_c: Mapped[int | None] = mapped_column(Integer, nullable=True)
    present: Mapped[bool] = mapped_column(Boolean)


class ArchivedComputeTime(Base):
    __tablename__ = "agent_message_compute_times"

    message_row_id: Mapped[str] = mapped_column(
        ForeignKey("agent_messages.id", ondelete="CASCADE"), primary_key=True
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AgentMessage(Base):
    __tablename__ = "agent_messages"
    __table_args__ = (
        UniqueConstraint("agent_id", "message_id", name="uq_telemetry_message"),
        UniqueConstraint("agent_id", "seq", name="uq_telemetry_sequence"),
        Index(
            "ix_agent_messages_source_observed",
            "agent_id",
            "node_id",
            "observed_at",
            postgresql_include=["seq", "received_at", "id", "message_kind"],
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(36))
    agent_id: Mapped[str] = mapped_column(String(128))
    node_id: Mapped[str] = mapped_column(ForeignKey("nodes.id"))
    seq: Mapped[int] = mapped_column(BigInteger)
    message_kind: Mapped[str] = mapped_column(String(16), server_default="telemetry")
    fingerprint: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied_to_current: Mapped[bool] = mapped_column(Boolean)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    compute_time: Mapped[ArchivedComputeTime | None] = relationship(
        cascade="all, delete-orphan", passive_deletes=True, lazy="raise"
    )


class AgentMessageReceipt(Base):
    __tablename__ = "agent_message_receipts"
    __table_args__ = (
        UniqueConstraint("agent_id", "message_id", name="uq_agent_message_receipt_id"),
        CheckConstraint(
            "seq > 0 AND length(fingerprint)=64",
            name="ck_agent_message_receipt_identity",
        ),
    )
    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[str] = mapped_column(String(36))
    fingerprint: Mapped[str] = mapped_column(String(64))
    applied_to_current: Mapped[bool] = mapped_column(Boolean)


class AgentArchiveState(Base):
    __tablename__ = "agent_archive_states"
    __table_args__ = (
        CheckConstraint("retired_through_seq>=0", name="ck_archive_retirement_prefix"),
        CheckConstraint(
            "receipts_compacted_through_seq>=0 AND "
            "receipts_compacted_through_seq<=retired_through_seq",
            name="ck_archive_receipt_compaction_prefix",
        ),
    )

    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("nodes.id"))
    retired_through_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    receipts_compacted_through_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")


class AgentReceiptBlock(Base):
    __tablename__ = "agent_receipt_blocks"
    __table_args__ = (
        UniqueConstraint("agent_id", "first_seq", name="uq_agent_receipt_block_start"),
        CheckConstraint(
            "first_seq>0 AND through_seq>=first_seq AND through_seq-first_seq<128 "
            "AND length(fingerprint)=64 AND length(packed_receipts)=(through_seq-first_seq+1)*49",
            name="ck_agent_receipt_block_shape",
        ),
        Index(
            "ix_agent_receipt_block_message_ids",
            "message_ids",
            postgresql_using="gin",
            postgresql_ops={"message_ids": "jsonb_path_ops"},
            postgresql_with={"fastupdate": "off"},
        ).ddl_if(dialect="postgresql"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agent_archive_states.agent_id"))
    first_seq: Mapped[int] = mapped_column(BigInteger)
    through_seq: Mapped[int] = mapped_column(BigInteger)
    packed_receipts: Mapped[bytes] = mapped_column(LargeBinary(6272))
    message_ids: Mapped[list[str]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    fingerprint: Mapped[str] = mapped_column(String(64))
