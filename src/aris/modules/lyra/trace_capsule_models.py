"""One bounded progress row per original source week; no per-trace replacement rows."""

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
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.models import UsageDerivation
from aris.modules.lyra.trace_retirement_models import TraceRetirementRow


class TraceCapsuleWorkRow(Base):
    __tablename__ = "usage_trace_capsule_work"
    __table_args__ = (
        Index("ix_trace_capsule_work_due", "state", "available_at"),
        CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "failures BETWEEN 0 AND 3 AND after_revision>=0 AND retired_count>=0 AND "
            "removed_bytes>=0 AND length(scope_fingerprint)=64 AND "
            "length(closed_receipt_fingerprint)=64 AND length(canonical_scope)>0 AND "
            "length(canonical_scope)<=8192 AND updated_at>=created_at AND "
            "((state='running' AND transient_guard=1) OR (state<>'running' AND "
            "transient_guard IS NULL)) AND "
            "((state IN ('ready','running','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_trace_capsule_work",
        ),
    )
    work_id: Mapped[str] = mapped_column(
        ForeignKey("usage_week_retention_work.id"),
        ForeignKey("usage_closed_ledger_work.work_id"),
        primary_key=True,
    )
    transient_guard: Mapped[int | None] = mapped_column(
        ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED"),
        nullable=True,
    )
    scope_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_scope: Mapped[str] = mapped_column(Text)
    closed_receipt_fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    failures: Mapped[int] = mapped_column(Integer, default=0)
    after_revision: Mapped[int] = mapped_column(BigInteger, default=0)
    retired_count: Mapped[int] = mapped_column(BigInteger, default=0)
    removed_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


# Original request bounds make a retained-source pin an indexed lookup rather
# than a scan of every protected derivation body for every old capsule batch.


# Preserve PostgreSQL CASE rendering as well as operator grouping so schema
# comparison can verify the indexed expression without spurious rebuilds.
_original_first = (
    "((((\n"
    "CASE\n"
    "    WHEN input_in_result THEN canonical_result::jsonb -> 'request'::text\n"
    "    ELSE canonical_request::jsonb\n"
    "END -> 'sources'::text) -> 0) ->> 'expected_seq'::text)::bigint)"
)
_original_last = (
    "((((\n"
    "CASE\n"
    "    WHEN input_in_result THEN canonical_result::jsonb -> 'request'::text\n"
    "    ELSE canonical_request::jsonb\n"
    "END -> 'sources'::text) -> '-1'::integer) ->> 'expected_seq'::text)::bigint)"
)
Index(
    "ix_trace_capsule_derivation_source",
    UsageDerivation.agent_id,
    UsageDerivation.node_id,
    text(_original_first),
    text(_original_last),
).ddl_if(dialect="postgresql")
_sqlite_request = (
    "CASE WHEN input_in_result THEN json_extract(canonical_result, '$.request') "
    "ELSE canonical_request END"
)
_sqlite_first = f"CAST(json_extract({_sqlite_request}, '$.sources[0].expected_seq') AS BIGINT)"
_sqlite_last = f"CAST(json_extract({_sqlite_request}, '$.sources[#-1].expected_seq') AS BIGINT)"
Index(
    "ix_trace_capsule_unknown_derivation_source",
    UsageDerivation.agent_id,
    UsageDerivation.node_id,
    UsageDerivation.id,
    postgresql_where=text(
        f"{_original_first} IS NULL OR {_original_last} IS NULL "
        f"OR {_original_first}<1 OR {_original_last}<{_original_first}"
    ),
    sqlite_where=text(
        f"{_sqlite_first} IS NULL OR {_sqlite_last} IS NULL "
        f"OR {_sqlite_first}<1 OR {_sqlite_last}<{_sqlite_first}"
    ),
)
Index(
    "ix_trace_capsule_retired_derivation_source",
    DerivationRetirementRow.node_id,
    text("((canonical_receipt::jsonb #>> '{provenance,first_seq}')::bigint)"),
    text("((canonical_receipt::jsonb #>> '{provenance,last_seq}')::bigint)"),
).ddl_if(dialect="postgresql")

Index("ix_trace_capsule_original_work", TraceRetirementRow.work_id)
