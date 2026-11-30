from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class ReadWorkflowRow(Base):
    __tablename__ = "read_workflow_registry"
    __table_args__ = (
        Index("ix_read_workflow_registry_state", "namespace", "state", "plugin_id"),
        CheckConstraint("state IN ('enabled','disabled','removed')", name="ck_read_workflow_state"),
        CheckConstraint("revision>0 AND updated_at>=created_at", name="ck_read_workflow_revision"),
        CheckConstraint(
            "length(manifest)>0 AND length(manifest)<=32768 AND length(fingerprint)=64",
            name="ck_read_workflow_manifest",
        ),
    )
    namespace: Mapped[str] = mapped_column(String(128), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(String(87), primary_key=True)
    manifest: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReadWorkflowHistoryRow(Base):
    __tablename__ = "read_workflow_history"
    __table_args__ = (
        ForeignKeyConstraint(
            ["namespace", "plugin_id"],
            ["read_workflow_registry.namespace", "read_workflow_registry.plugin_id"],
            name="fk_read_workflow_history_registry",
        ),
        UniqueConstraint("namespace", "plugin_id", "revision", name="uq_read_workflow_history"),
        CheckConstraint("revision>0", name="ck_read_workflow_history_revision"),
        CheckConstraint("action IN ('saved','state_changed')", name="ck_read_workflow_action"),
        CheckConstraint(
            "length(request_fingerprint)=64 AND length(result_fingerprint)=64 "
            "AND length(canonical_result)>0 AND length(canonical_result)<=65536",
            name="ck_read_workflow_history_content",
        ),
    )
    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    plugin_id: Mapped[str] = mapped_column(String(87))
    revision: Mapped[int] = mapped_column(Integer)
    actor_id: Mapped[str] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(16))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    result_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_result: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
