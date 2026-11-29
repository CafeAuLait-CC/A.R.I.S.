"""A durable fence for unfinished builds that have been explicitly abandoned."""

from sqlalchemy import CheckConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class CoverageBuildLifecycleRow(Base):
    __tablename__ = "usage_coverage_build_lifecycle"
    __table_args__ = (
        CheckConstraint(
            "(state='active' AND canonical_abandonment IS NULL) OR "
            "(state='abandoned' AND canonical_abandonment IS NOT NULL "
            "AND length(canonical_abandonment)>0 AND length(canonical_abandonment)<=8192)",
            name="ck_build_lifecycle_state",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    canonical_abandonment: Mapped[str | None] = mapped_column(Text)
