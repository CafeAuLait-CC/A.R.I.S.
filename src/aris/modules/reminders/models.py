from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class ReminderRow(Base):
    __tablename__ = "personal_reminders"
    __table_args__ = (
        Index("ix_personal_reminders_owner", "namespace", "owner_id", "state", "id"),
        CheckConstraint(
            "state IN ('scheduled','cancelled','dispatching','expired')",
            name="ck_personal_reminder_state",
        ),
        CheckConstraint(
            "version>0 AND updated_at>=created_at AND due_at>created_at",
            name="ck_personal_reminder_time",
        ),
        CheckConstraint(
            "length(body)>0 AND length(body)<=1000 AND length(fingerprint)=64",
            name="ck_personal_reminder_body",
        ),
        CheckConstraint(
            "(series_id IS NULL AND series_ordinal IS NULL) OR "
            "(series_id IS NOT NULL AND series_ordinal IS NOT NULL AND series_ordinal>=0)",
            name="ck_personal_reminder_series_link",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    owner_id: Mapped[str] = mapped_column(String(36))
    notice_event_id: Mapped[str] = mapped_column(String(36), unique=True)
    body: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer)
    series_id: Mapped[str | None] = mapped_column(
        ForeignKey("personal_reminder_series.id", name="fk_personal_reminders_series")
    )
    series_ordinal: Mapped[int | None] = mapped_column(Integer)


class ReminderSeriesRow(Base):
    __tablename__ = "personal_reminder_series"
    __table_args__ = (
        Index("ix_personal_reminder_series_owner", "namespace", "owner_id", "state", "id"),
        CheckConstraint(
            "state IN ('active','cancelled','completed')", name="ck_personal_reminder_series_state"
        ),
        CheckConstraint(
            "version>0 AND ordinal>=0 AND skipped>=0 AND updated_at>=created_at",
            name="ck_personal_reminder_series_progress",
        ),
        CheckConstraint(
            "length(definition)>0 AND length(definition)<=8192 AND length(fingerprint)=64",
            name="ck_personal_reminder_series_definition",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    owner_id: Mapped[str] = mapped_column(String(36))
    definition: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64))
    current_id: Mapped[str] = mapped_column(String(36))
    ordinal: Mapped[int] = mapped_column(Integer)
    skipped: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
