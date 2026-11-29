from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, Text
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
