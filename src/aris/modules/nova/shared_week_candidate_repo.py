"""Append-only reviewed source material for a shared-use week."""

from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract
from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.scheduler.schemas import canonical
from aris.core.time import utc
from aris.modules.lyra.shared_day_revision import Digest, SharedDayRevision
from aris.modules.nova.coverage_schedule_schemas import schedule_canonical, schedule_fingerprint
from aris.modules.nova.report_correction_models import SharedWeekCandidateRow
from aris.modules.nova.report_correction_schemas import ReportVersionReference

ACTION = "nova.shared_week.reviewed"
MAX_BODY = 2 * 1024 * 1024


def candidate_source_key(
    original: ReportVersionReference,
    selected: ReportVersionReference,
    fingerprints: tuple[str, ...],
) -> str:
    return schedule_fingerprint(
        "shared_week_review_sources",
        canonical(
            [
                original.model_dump(mode="json"),
                selected.model_dump(mode="json"),
                sorted(fingerprints),
            ]
        ),
    )


class ReviewedSharedWeek(AccessContract):
    original: ReportVersionReference
    selected: ReportVersionReference
    projection_fingerprint: Digest
    revisions: tuple[SharedDayRevision, ...] = Field(min_length=1, max_length=7)
    reviewed_by: UUID
    reviewed_at: AwareDatetime

    @property
    def source_key(self) -> str:
        return candidate_source_key(
            self.original,
            self.selected,
            tuple(fp for day in self.revisions for fp in day.evidence_fingerprints),
        )

    @model_validator(mode="after")
    def bounded_days(self) -> "ReviewedSharedWeek":
        days = tuple(r.selected.day for r in self.revisions)
        if days != tuple(sorted(set(days))) or len({r.node_id for r in self.revisions}) != 1:
            raise ValueError("Each reviewed day must belong to the same node and occur once")
        return self

    def audit_changes(self) -> dict[str, str]:
        return {
            "original": str(self.original.id),
            "selection": self.selected.fingerprint,
            "sources": self.source_key,
            "projection": self.projection_fingerprint,
        }


class SharedWeekCandidateRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def by_source(self, key: str) -> ReviewedSharedWeek | None:
        row = SharedWeekCandidateRow
        return self._checked(self.db.scalar(select(row).where(row.source_key == key)))

    def latest(self, original_id: UUID) -> ReviewedSharedWeek | None:
        row = SharedWeekCandidateRow
        query = (
            select(row)
            .join(AuditEntry, AuditEntry.id == row.audit_id)
            .where(row.original_report_id == str(original_id))
            .order_by(AuditEntry.recorded_at.desc(), row.fingerprint)
            .limit(1)
        )
        return self._checked(self.db.scalar(query))

    def exact(self, original_id: UUID, fingerprint: str) -> ReviewedSharedWeek | None:
        row = SharedWeekCandidateRow
        return self._checked(
            self.db.scalar(
                select(row).where(
                    row.original_report_id == str(original_id), row.fingerprint == fingerprint
                )
            )
        )

    def _checked(self, row: SharedWeekCandidateRow | None) -> ReviewedSharedWeek | None:
        if row is None:
            return None
        try:
            raw = row.canonical_candidate
            if len(raw.encode()) > MAX_BODY:
                raise ValueError("size")
            candidate = ReviewedSharedWeek.model_validate_json(raw)
            audit = self.db.get(AuditEntry, row.audit_id)
            if (
                schedule_canonical(candidate) != raw
                or (row.fingerprint, row.source_key, row.original_report_id)
                != (
                    candidate.projection_fingerprint,
                    candidate.source_key,
                    str(candidate.original.id),
                )
                or audit is None
                or (audit.action, audit.actor, audit.target, utc(audit.recorded_at), audit.changes)
                != (
                    ACTION,
                    str(candidate.reviewed_by),
                    candidate.revisions[0].node_id,
                    candidate.reviewed_at,
                    candidate.audit_changes(),
                )
            ):
                raise ValueError("audit or source binding")
            return candidate
        except (ValueError, TypeError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Reviewed shared week is inconsistent", 503
            ) from None

    def add(self, candidate: ReviewedSharedWeek, request_id: str) -> None:
        raw = schedule_canonical(candidate)
        if len(raw.encode()) > MAX_BODY:
            raise DomainError("VALIDATION_ERROR", "Reviewed week exceeds its storage budget", 422)
        audit_id = str(uuid4())
        self.db.add(
            AuditEntry(
                id=audit_id,
                action=ACTION,
                actor=str(candidate.reviewed_by),
                target=candidate.revisions[0].node_id,
                recorded_at=candidate.reviewed_at,
                changes=candidate.audit_changes(),
                request_id=request_id,
            )
        )
        self.db.flush()
        self.db.add(
            SharedWeekCandidateRow(
                original_report_id=str(candidate.original.id),
                fingerprint=candidate.projection_fingerprint,
                source_key=candidate.source_key,
                audit_id=audit_id,
                canonical_candidate=raw,
            )
        )
        self.db.flush()
