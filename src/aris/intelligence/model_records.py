"""Private persistence models for model connections and external invocation attempts."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class ModelWorkspaceBudgetRow(Base):
    __tablename__ = "model_workspace_budgets"
    __table_args__ = (
        CheckConstraint("version>0", name="ck_model_workspace_budget_version"),
        CheckConstraint(
            "length(settings)>0 AND length(settings)<=1024",
            name="ck_model_workspace_budget_settings",
        ),
    )
    identity_provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    identity_namespace: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    settings: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ModelConnectionRow(Base):
    __tablename__ = "model_connections"
    __table_args__ = (
        CheckConstraint("version>0", name="ck_model_connection_version"),
        CheckConstraint(
            "length(configuration)>0 AND length(configuration)<=16384",
            name="ck_model_connection_config",
        ),
        Index(
            "ix_model_connections_workspace", "identity_provider", "identity_namespace", "enabled"
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    identity_provider: Mapped[str] = mapped_column(String(64))
    identity_namespace: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(96))
    configuration: Mapped[str] = mapped_column(Text)
    pricing: Mapped[str | None] = mapped_column(
        Text,
        CheckConstraint(
            "pricing IS NULL OR (length(pricing)>0 AND length(pricing)<=512)",
            name="ck_model_connection_pricing",
        ),
        nullable=True,
    )
    credential_id: Mapped[str] = mapped_column(String(36))
    shared: Mapped[bool] = mapped_column(Boolean)
    enabled: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ModelConversationRow(Base):
    __tablename__ = "model_conversations"
    __table_args__ = (
        CheckConstraint("version>0 AND version<=2000", name="ck_model_conversation_version"),
        CheckConstraint(
            "length(title)>0 AND length(title)<=96", name="ck_model_conversation_title"
        ),
        CheckConstraint("length(connection_boundary)=64", name="ck_model_conversation_boundary"),
        CheckConstraint(
            "dialogue_limits IS NULL OR "
            "(length(dialogue_limits)>0 AND length(dialogue_limits)<=512)",
            name="ck_model_dialogue_limits",
        ),
        CheckConstraint(
            "(closed_at IS NULL AND closed_reason IS NULL) OR "
            "(closed_at IS NOT NULL AND closed_reason IS NOT NULL "
            "AND closed_reason='owner_ended' AND closed_at>=created_at)",
            name="ck_model_dialogue_closed",
        ),
        Index("ix_model_conversations_owner_time", "owner_id", "updated_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    identity_provider: Mapped[str] = mapped_column(String(64))
    identity_namespace: Mapped[str] = mapped_column(String(128))
    connection_id: Mapped[str] = mapped_column(ForeignKey("model_connections.id"))
    connection_boundary: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(96))
    version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dialogue_limits: Mapped[str | None] = mapped_column(Text, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)


class ModelRunRow(Base):
    __tablename__ = "model_runs"
    __table_args__ = (
        UniqueConstraint("owner_id", "client_request_id", name="uq_model_run_request"),
        CheckConstraint(
            "state IN ('pending','running','completed','failed','interrupted','cancelled')",
            name="ck_model_run_state",
        ),
        CheckConstraint(
            "length(prompt)>0 AND length(prompt)<=8192 AND length(answer)<=65536",
            name="ck_model_run_content",
        ),
        CheckConstraint("length(input_fingerprint)=64", name="ck_model_run_input"),
        Index("ix_model_runs_owner_time", "owner_id", "created_at"),
        Index("uq_model_run_conversation_turn", "conversation_id", "turn_index", unique=True),
        Index(
            "uq_model_run_active_owner",
            "owner_id",
            unique=True,
            postgresql_where=text("state IN ('pending','running')"),
            sqlite_where=text("state IN ('pending','running')"),
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    identity_provider: Mapped[str] = mapped_column(String(64))
    identity_namespace: Mapped[str] = mapped_column(String(128))
    host_id: Mapped[str] = mapped_column(String(64))
    client_request_id: Mapped[str] = mapped_column(String(36))
    connection_id: Mapped[str] = mapped_column(ForeignKey("model_connections.id"))
    connection_version: Mapped[int] = mapped_column(Integer)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("model_conversations.id"))
    turn_index: Mapped[int | None] = mapped_column(
        Integer,
        CheckConstraint(
            "(conversation_id IS NULL AND turn_index IS NULL) OR "
            "(conversation_id IS NOT NULL AND turn_index IS NOT NULL "
            "AND turn_index>0 AND turn_index<=2000)",
            name="ck_model_run_conversation_turn",
        ),
    )
    context_turns: Mapped[int] = mapped_column(
        Integer,
        CheckConstraint("context_turns>=0 AND context_turns<=16", name="ck_model_run_context"),
        server_default="0",
        default=0,
    )
    context_omitted: Mapped[int] = mapped_column(
        Integer,
        CheckConstraint("context_omitted>=0", name="ck_model_run_context_omitted"),
        server_default="0",
        default=0,
    )
    input_fingerprint: Mapped[str] = mapped_column(String(64))
    prompt: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    result_details: Mapped[str] = mapped_column(
        Text,
        CheckConstraint(
            "length(result_details)>=2 AND length(result_details)<=196608",
            name="ck_model_run_details",
        ),
        server_default="{}",
        default="{}",
    )
    state: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ModelInvocationRow(Base):
    __tablename__ = "model_invocations"
    __table_args__ = (
        UniqueConstraint("run_id", "ordinal", name="uq_model_invocation_step"),
        CheckConstraint(
            "ordinal>0 AND ordinal<=8 AND connection_version>0", name="ck_model_invocation_step"
        ),
        CheckConstraint(
            "state IN ('started','completed','tool_calls','incomplete','refused',"
            "'failed','interrupted')",
            name="ck_model_invocation_state",
        ),
        CheckConstraint(
            "(input_tokens IS NULL OR input_tokens>=0) "
            "AND (output_tokens IS NULL OR output_tokens>=0) "
            "AND (cost_usd IS NULL OR cost_usd>=0)",
            name="ck_model_invocation_usage",
        ),
        CheckConstraint(
            "length(request_fingerprint)=64 AND length(usage_report)<=16384",
            name="ck_model_invocation_report",
        ),
        Index("ix_model_invocations_owner_time", "owner_id", "started_at"),
        Index("ix_model_invocations_time", "started_at", "run_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("model_runs.id"))
    ordinal: Mapped[int] = mapped_column(Integer)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("model_connections.id"))
    connection_version: Mapped[int] = mapped_column(Integer)
    protocol: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(256))
    role_id: Mapped[str] = mapped_column(String(32))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 9))
    pricing_snapshot: Mapped[str | None] = mapped_column(
        Text,
        CheckConstraint(
            "pricing_snapshot IS NULL OR "
            "(length(pricing_snapshot)>0 AND length(pricing_snapshot)<=512)",
            name="ck_model_invocation_pricing",
        ),
        nullable=True,
    )
    usage_report: Mapped[str] = mapped_column(Text)
    provider_request_id: Mapped[str | None] = mapped_column(String(256))
    response_id: Mapped[str | None] = mapped_column(String(256))
    error_code: Mapped[str | None] = mapped_column(String(64))
