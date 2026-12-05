from sqlalchemy import BigInteger, CheckConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class SamplingIncidentRow(Base):
    __tablename__ = "gpu_sampling_incidents"
    __table_args__ = (
        CheckConstraint(
            "first_seq > 0 AND length(canonical_record) BETWEEN 1 AND 8192",
            name="ck_gpu_sampling_incident_value",
        ),
    )

    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    first_seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    canonical_record: Mapped[str] = mapped_column(Text)


class SamplingScanRow(Base):
    __tablename__ = "gpu_sampling_scan_progress"
    __table_args__ = (
        CheckConstraint(
            "through_seq >= 0 AND length(canonical_position) BETWEEN 1 AND 1048576",
            name="ck_gpu_sampling_scan_value",
        ),
    )

    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    through_seq: Mapped[int] = mapped_column(BigInteger)
    canonical_position: Mapped[str] = mapped_column(Text)
