"""A selected report remains distinct from its immutable original period result."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import model_validator
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_rollup import CoverageDuration
from aris.modules.lyra.weekly_from_daily import WeeklyFromDaily
from aris.modules.nova.coverage_schedule_schemas import DailyCoveragePeriodResult
from aris.modules.nova.published_shared_day import PublishedSharedDay, apply_shared_transfers
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import (
    ReportVersionReference,
    StoredReportPublication,
)


class ReportVersionRead(AccessContract):
    source: Literal["original", "published"]
    reference: ReportVersionReference | None = None

    @model_validator(mode="after")
    def exact_version(self) -> "ReportVersionRead":
        if (self.source == "published") != (self.reference is not None):
            raise ValueError("Published report reading requires one exact selection reference")
        return self


@dataclass(frozen=True)
class SelectedCoverageReport:
    original: DailyCoveragePeriodResult
    publication: StoredReportPublication | None

    @property
    def report(self) -> WeeklyFromDaily:
        return self.publication.report if self.publication else self.original.report

    @property
    def shared_days(self) -> dict[date, PublishedSharedDay]:
        return {d.source.day: d for d in self.publication.shared_days} if self.publication else {}

    @property
    def durations(self) -> tuple[CoverageDuration, ...]:
        if not self.publication or not self.publication.shared_days:
            return self.report.durations
        return apply_shared_transfers(
            self.report.durations, (r for d in self.publication.shared_days for r in d.transfers)
        )

    @property
    def coverage(self) -> Literal["complete", "partial", "unknown"]:
        shared = self.shared_days
        if not shared:
            return self.report.coverage
        states = {
            shared[d.day].coverage if d.day in shared else d.coverage for d in self.report.days
        }
        if states == {"complete"}:
            return "complete"
        return "unknown" if states == {"unknown"} else "partial"

    @property
    def week(self) -> date:
        return self.original.week

    @property
    def id(self) -> UUID:
        return self.publication.id if self.publication else self.original.id

    @property
    def fingerprint(self) -> str:
        return self.publication.fingerprint if self.publication else self.original.fingerprint

    @property
    def saved_at(self) -> datetime:
        return self.publication.published_at if self.publication else self.original.created_at

    @property
    def version(self) -> ReportVersionRead:
        return (
            ReportVersionRead(source="published", reference=self.publication.reference)
            if self.publication
            else ReportVersionRead(source="original")
        )


def checked_report_selection(
    original: DailyCoveragePeriodResult,
    publication: StoredReportPublication | None,
    *,
    now: datetime,
) -> SelectedCoverageReport:
    if publication is not None and (
        publication.request.original
        != ReportVersionReference(id=original.id, fingerprint=original.fingerprint)
        or publication.request.plan_id != original.schedule_id
        or publication.definition_fingerprint != original.definition_fingerprint
        or publication.week != original.week
        or publication.report.query != original.report.query
        or not original.created_at <= publication.published_at <= now
    ):
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Published report source differs from its original", 503
        )
    return SelectedCoverageReport(original=original, publication=publication)


def select_report(
    db: Session,
    original: DailyCoveragePeriodResult,
    *,
    now: datetime,
    version: ReportVersionRead | None = None,
) -> SelectedCoverageReport:
    repo = ReportPublicationRepository(db)
    if version is None:
        publication = repo.current(original.id)
    elif version.source == "original":
        publication = None
    else:
        assert version.reference is not None
        publication = repo.exact(original.id, version.reference.id)
        if publication is None or publication.reference != version.reference:
            raise DomainError("NOT_FOUND", "This published report version is unavailable", 404)
    return checked_report_selection(original, publication, now=now)
