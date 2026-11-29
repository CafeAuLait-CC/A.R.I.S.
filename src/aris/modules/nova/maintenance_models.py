"""Private immutable per-GPU maintenance history."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class MaintenanceCalendarRow(Base):
    __tablename__ = "reservation_maintenance_calendars"
    __table_args__ = (
        UniqueConstraint("namespace", "gpu_uuid", "revision", name="uq_maintenance_revision"),
        UniqueConstraint("command_id", "gpu_uuid", name="uq_maintenance_command_gpu"),
        CheckConstraint(
            "revision>0 AND ((revision=1 AND previous_id IS NULL) OR "
            "(revision>1 AND previous_id IS NOT NULL))",
            name="ck_maintenance_revision",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_calendar)>0 "
            "AND length(canonical_calendar)<=65536",
            name="ck_maintenance_size",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(256))
    node_id: Mapped[str] = mapped_column(String(128), index=True)
    gpu_uuid: Mapped[str] = mapped_column(String(128))
    revision: Mapped[int] = mapped_column(BigInteger)
    previous_id: Mapped[str | None] = mapped_column(
        ForeignKey("reservation_maintenance_calendars.id")
    )
    published_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    command_id: Mapped[str] = mapped_column(ForeignKey("commands.id"))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_calendar: Mapped[str] = mapped_column(Text)
