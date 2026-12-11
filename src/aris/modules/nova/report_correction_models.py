"""Private correction work and append-only closed-week selections."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from aris.core.db import Base


class SharedWeekCandidateRow(Base):
    __tablename__ = "report_shared_week_candidates"
    __table_args__ = (
        CheckConstraint(
            "length(fingerprint)=64 AND length(source_key)=64 AND "
            "length(canonical_candidate) BETWEEN 1 AND 2097152",
            name="ck_reviewed_shared_week",
        ),
    )
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_key: Mapped[str] = mapped_column(String(64), unique=True)
    original_report_id: Mapped[str] = mapped_column(ForeignKey("weekly_daily_coverage_results.id"))
    audit_id: Mapped[str] = mapped_column(ForeignKey("audit_logs.id"), unique=True)
    canonical_candidate: Mapped[str] = mapped_column(Text)


class ReportCorrectionWorkRow(Base):
    __tablename__ = "report_correction_work"
    __table_args__ = (
        UniqueConstraint("command_id", name="uq_report_correction_work_command"),
        Index(
            "uq_report_correction_active_day",
            "original_report_id",
            "day",
            unique=True,
            postgresql_where=text("state IN ('pending','running')"),
            sqlite_where=text("state IN ('pending','running')"),
        ),
        CheckConstraint(
            "state IN ('pending','running','ready','no_changes','failed','cancelled')",
            name="ck_report_correction_work_state",
        ),
        CheckConstraint(
            "stage IN ('prepare','verify','seal','complete')",
            name="ck_report_correction_work_stage",
        ),
        CheckConstraint(
            "attempts>=0 AND consecutive_failures>=0 AND consecutive_failures<=3 "
            "AND steps>=0 AND updated_at>=created_at",
            name="ck_report_correction_work_progress",
        ),
        CheckConstraint(
            "((state='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at>updated_at AND available_at=lease_expires_at) OR "
            "(state<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL))",
            name="ck_report_correction_work_lease",
        ),
        CheckConstraint(
            "((state IN ('ready','no_changes','failed','cancelled') AND stage='complete' "
            "AND available_at IS NULL) OR (state IN ('pending','running') "
            "AND stage<>'complete' AND available_at IS NOT NULL))",
            name="ck_report_correction_work_terminal",
        ),
        CheckConstraint(
            "length(request_fingerprint)=64 AND length(canonical_request)>0 "
            "AND length(canonical_request)<=8192 AND length(canonical_progress)<=8192",
            name="ck_report_correction_work_size",
        ),
        CheckConstraint(
            (
                "state<>'ready' OR (verified_fingerprint IS NOT NULL AND "
                "length(verified_fingerprint)=64 AND candidate_fingerprint IS NOT NULL AND "
                "length(candidate_fingerprint)=64)"
            ),
            name="ck_report_correction_work_ready",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128), index=True)
    node_id: Mapped[str] = mapped_column(String(128))
    plan_id: Mapped[str] = mapped_column(ForeignKey("weekly_coverage_schedules.id"))
    original_report_id: Mapped[str] = mapped_column(
        ForeignKey("weekly_daily_coverage_results.id"), index=True
    )
    day: Mapped[date] = mapped_column(Date)
    revision_id: Mapped[str] = mapped_column(String(36), unique=True)
    command_id: Mapped[str] = mapped_column(ForeignKey("commands.id"))
    prepared_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_request: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_token: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer)
    consecutive_failures: Mapped[int] = mapped_column(Integer)
    steps: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(String(64))
    verified_fingerprint: Mapped[str | None] = mapped_column(String(64))
    candidate_fingerprint: Mapped[str | None] = mapped_column(String(64))
    canonical_progress: Mapped[str] = mapped_column(Text)


class ReportPublicationRow(Base):
    __tablename__ = "report_revision_publications"
    __table_args__ = (
        UniqueConstraint("original_report_id", "revision", name="uq_report_publication_revision"),
        UniqueConstraint("command_id", name="uq_report_publication_command"),
        CheckConstraint(
            "revision>=1 AND ((revision=1 AND previous_id IS NULL) OR "
            "(revision>1 AND previous_id IS NOT NULL))",
            name="ck_report_publication_revision",
        ),
        CheckConstraint(
            "length(fingerprint)=64 AND length(original_fingerprint)=64 "
            "AND length(definition_fingerprint)=64 AND length(canonical_publication)>0 "
            "AND length(canonical_publication)<=524288",
            name="ck_report_publication_size",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128))
    plan_id: Mapped[str] = mapped_column(ForeignKey("weekly_coverage_schedules.id"))
    original_report_id: Mapped[str] = mapped_column(ForeignKey("weekly_daily_coverage_results.id"))
    original_fingerprint: Mapped[str] = mapped_column(String(64))
    definition_fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(BigInteger)
    previous_id: Mapped[str | None] = mapped_column(ForeignKey("report_revision_publications.id"))
    command_id: Mapped[str] = mapped_column(ForeignKey("commands.id"))
    published_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    week: Mapped[date] = mapped_column(Date)
    node_id: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    canonical_publication: Mapped[str] = mapped_column(Text)
