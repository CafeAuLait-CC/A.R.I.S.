"""Only absent/recovered inventory episodes are rows; normal frames use the old cursor."""

from sqlalchemy import BigInteger, CheckConstraint, ForeignKeyConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class GpuPresenceIncidentRow(Base):
    __tablename__ = "gpu_presence_incidents"
    __table_args__ = (
        CheckConstraint(
            "first_seq>0 AND length(gpu_uuid) BETWEEN 1 AND 128 AND "
            "length(canonical_record) BETWEEN 1 AND 8192",
            name="ck_gpu_presence_incident_value",
        ),
        ForeignKeyConstraint(
            ("node_id", "agent_id"),
            ("gpu_sampling_scan_progress.node_id", "gpu_sampling_scan_progress.agent_id"),
            name="fk_gpu_presence_scan_source",
        ),
    )
    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    first_seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    gpu_uuid: Mapped[str] = mapped_column(String(128), primary_key=True)
    canonical_record: Mapped[str] = mapped_column(Text)
