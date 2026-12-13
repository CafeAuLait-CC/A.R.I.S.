"""Nova's private append-only administrator-confirmed settings."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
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


class QuotaSettingsRow(Base):
    __tablename__ = "quota_policy_settings"
    __table_args__ = (
        UniqueConstraint("namespace", "name", "revision", name="uq_quota_settings_revision"),
        UniqueConstraint("command_id", name="uq_quota_settings_command"),
        CheckConstraint("revision>1 AND source_version>0", name="ck_quota_settings_revision"),
        CheckConstraint(
            "length(fingerprint)=64 AND length(runtime_fingerprint)=64 "
            "AND length(source_fingerprint)=64 AND length(canonical_settings)>0 "
            "AND length(canonical_settings)<=65536",
            name="ck_quota_settings_body",
        ),
        CheckConstraint(
            "(previous_settings_id IS NULL AND previous_id=legacy_anchor_id) OR "
            "(previous_settings_id IS NOT NULL AND previous_id=previous_settings_id)",
            name="ck_quota_settings_predecessor",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(BigInteger)
    source_id: Mapped[str] = mapped_column(ForeignKey("policy_versions.id"))
    source_version: Mapped[int] = mapped_column(Integer)
    source_fingerprint: Mapped[str] = mapped_column(String(64))
    previous_id: Mapped[str] = mapped_column(String(36))
    previous_settings_id: Mapped[str | None] = mapped_column(ForeignKey("quota_policy_settings.id"))
    legacy_anchor_id: Mapped[str] = mapped_column(ForeignKey("policy_enforcements.id"))
    published_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    command_id: Mapped[str] = mapped_column(ForeignKey("commands.id"))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    runtime_fingerprint: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_settings: Mapped[str] = mapped_column(Text)
