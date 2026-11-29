"""Private append-only formal selections; shadow publication history stays separate."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class PolicyEnforcementRow(Base):
    __tablename__ = "policy_enforcements"
    __table_args__ = (
        UniqueConstraint("namespace", "name", "revision", name="uq_policy_enforcement_revision"),
        UniqueConstraint("command_id", name="uq_policy_enforcement_command"),
        CheckConstraint(
            "revision>0 AND ((revision=1 AND previous_id IS NULL) OR "
            "(revision>1 AND previous_id IS NOT NULL))",
            name="ck_policy_enforcement_revision",
        ),
        CheckConstraint(
            "((enabled=true AND source_id IS NOT NULL AND source_version IS NOT NULL "
            "AND source_version>0 "
            "AND source_fingerprint IS NOT NULL AND length(source_fingerprint)=64 "
            "AND shadow_publication_id IS NOT NULL) OR "
            "(enabled=false AND source_id IS NULL AND source_version IS NULL "
            "AND source_fingerprint IS NULL AND shadow_publication_id IS NULL))",
            name="ck_policy_enforcement_source",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(runtime_fingerprint)=64 "
            "AND length(requirements_fingerprint)=64 AND length(canonical_enforcement)>0 "
            "AND length(canonical_enforcement)<=65536",
            name="ck_policy_enforcement_size",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean)
    source_id: Mapped[str | None] = mapped_column(ForeignKey("policy_versions.id"))
    source_version: Mapped[int | None] = mapped_column(Integer)
    source_fingerprint: Mapped[str | None] = mapped_column(String(64))
    shadow_publication_id: Mapped[str | None] = mapped_column(ForeignKey("policy_publications.id"))
    previous_id: Mapped[str | None] = mapped_column(ForeignKey("policy_enforcements.id"))
    published_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    command_id: Mapped[str] = mapped_column(ForeignKey("commands.id"))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    runtime_fingerprint: Mapped[str] = mapped_column(String(64))
    requirements_fingerprint: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_enforcement: Mapped[str] = mapped_column(Text)
