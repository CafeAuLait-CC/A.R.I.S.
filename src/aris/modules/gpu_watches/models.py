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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class GpuWatchRow(Base):
    __tablename__ = "personal_gpu_watches"
    __table_args__ = (
        Index("ix_gpu_watches_owner", "namespace", "owner_id", "created_at", "id"),
        Index("ix_gpu_watches_waiting", "namespace", "state", "expires_at", "id"),
        Index(
            "uq_gpu_watches_waiting_node",
            "namespace",
            "owner_id",
            "node_id",
            unique=True,
            postgresql_where=text("state='waiting'"),
            sqlite_where=text("state='waiting'"),
        ),
        CheckConstraint(
            "state IN ('waiting','notified','cancelled','expired','stopped')",
            name="ck_gpu_watches_state",
        ),
        CheckConstraint(
            "version>0 AND expires_at>created_at AND updated_at>=created_at "
            "AND sample_seq>=0 AND samples>=0 AND length(fingerprint)=64",
            name="ck_gpu_watches_progress",
        ),
        CheckConstraint(
            "(candidate_gpu IS NULL AND candidate_since IS NULL AND samples=0) OR "
            "(candidate_gpu IS NOT NULL AND candidate_since IS NOT NULL AND samples>0)",
            name="ck_gpu_watches_candidate",
        ),
        CheckConstraint(
            "(state='notified' AND fired_event_id IS NOT NULL AND fired_gpu IS NOT NULL) OR "
            "(state<>'notified' AND fired_event_id IS NULL AND fired_gpu IS NULL)",
            name="ck_gpu_watches_notice",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    node_id: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer)
    sample_agent: Mapped[str | None] = mapped_column(String(128))
    sample_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    sample_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    candidate_gpu: Mapped[str | None] = mapped_column(String(128))
    candidate_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    samples: Mapped[int] = mapped_column(Integer, default=0)
    fired_event_id: Mapped[str | None] = mapped_column(
        ForeignKey("domain_events.event_id"), unique=True
    )
    fired_gpu: Mapped[str | None] = mapped_column(Text)
