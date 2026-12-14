"""Closed-week correction work and immutable explicit report selections."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid5

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    JsonValue,
    PlainSerializer,
    field_validator,
    model_validator,
)

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.core.scheduler.schemas import canonical
from aris.modules.lyra.shared_day_evidence import MAX_SOURCE_REPORTS
from aris.modules.lyra.weekly_from_daily import WeeklyFromDaily
from aris.modules.nova.coverage_schedule_schemas import schedule_canonical, schedule_fingerprint
from aris.modules.nova.published_shared_day import PublishedSharedDay
from aris.modules.vega.usage_archive_schemas import MAX_ARCHIVE_SEQ

MAX_CORRECTION_JOBS_PER_REPORT = 32
MAX_CORRECTION_PUBLICATION_BYTES = 524288
CORRECT_REPORTS_PERMISSION = "usage.correct_reports"


class ReportVersionReference(AccessContract):
    id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class ReportLedgerChangeQuery(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    selected: ReportVersionReference


class ReportLedgerChanges(AccessContract):
    node_id: str
    selected: ReportVersionReference
    checked_days: tuple[date, ...] = Field(max_length=7)
    changed_days: tuple[date, ...] = Field(max_length=7)
    read_at: AwareDatetime

    @model_validator(mode="after")
    def exact_days(self) -> "ReportLedgerChanges":
        if (
            tuple(sorted(set(self.checked_days))) != self.checked_days
            or tuple(sorted(set(self.changed_days))) != self.changed_days
            or set(self.changed_days) - set(self.checked_days)
        ):
            raise ValueError("Changed reporting days must belong to the exact checked calendar")
        return self


class ReviewSharedWeek(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    selected: ReportVersionReference
    expected_projection_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class SharedReportDay(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    selected: ReportVersionReference
    day: date


def _parse_packet_sequence(value: object) -> object:
    if (
        isinstance(value, str)
        and 1 <= len(value) <= 19
        and value.isascii()
        and value.isdecimal()
        and not value.startswith("0")
    ):
        return int(value)
    return value


# Browser numbers cannot represent the full archive sequence space exactly.
PacketSequence = Annotated[
    int,
    Field(ge=1, le=MAX_ARCHIVE_SEQ, strict=True),
    BeforeValidator(_parse_packet_sequence),
    PlainSerializer(str, return_type=str, when_used="json"),
]


class SharedReportRange(SharedReportDay):
    first_seq: PacketSequence
    last_seq: PacketSequence

    @model_validator(mode="after")
    def bounded_range(self) -> "SharedReportRange":
        if not 1 <= self.last_seq - self.first_seq + 1 <= MAX_SOURCE_REPORTS:
            raise ValueError("Select one bounded shared source range")
        return self


class SealReportSharedDay(SharedReportRange):
    expected_evidence_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class PrepareReportCorrection(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    day: date
    expected_current: ReportVersionReference | None


class CancelReportCorrection(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    work_id: UUID
    expected_work_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class ReportCorrectionRequest(AccessContract):
    id: UUID
    namespace: IdentityNamespace
    plan_id: UUID
    definition_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    node_id: str = Field(min_length=1, max_length=128)
    original: ReportVersionReference
    baseline_day: ReportVersionReference
    expected_publication: ReportVersionReference | None
    day: date
    revision_id: UUID
    prepared_by: UUID
    command_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def week(self) -> date:
        return self.day - timedelta(days=self.day.weekday())

    def content_fingerprint(self) -> str:
        return schedule_fingerprint(
            "report_correction_request", schedule_canonical(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def deterministic_work(self) -> "ReportCorrectionRequest":
        if (
            self.id != uuid5(self.command_id, "aris.nova.report-correction-work")
            or self.revision_id != uuid5(self.id, "daily-revision")
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Correction work differs from its originating command and source")
        return self


CorrectionState = Literal["pending", "running", "ready", "no_changes", "failed", "cancelled"]
CorrectionStage = Literal["prepare", "verify", "seal", "complete"]


class ReportCorrectionWork(AccessContract):
    request: ReportCorrectionRequest
    state: CorrectionState
    stage: CorrectionStage
    created_at: AwareDatetime
    updated_at: AwareDatetime
    available_at: AwareDatetime | None
    lease_token: UUID | None = None
    lease_expires_at: AwareDatetime | None = None
    attempts: int = Field(ge=0, le=2147483647, strict=True)
    consecutive_failures: int = Field(ge=0, le=3, strict=True)
    steps: int = Field(ge=0, le=2147483647, strict=True)
    reason: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    verified_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    candidate_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    progress: dict[str, JsonValue] = Field(default_factory=dict, repr=False)

    @property
    def state_fingerprint(self) -> str:
        return schedule_fingerprint("report_correction_state", schedule_canonical(self))

    @field_validator("created_at", "updated_at", "available_at", "lease_expires_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def bounded_progress(self) -> "ReportCorrectionWork":
        terminal = self.state in {"ready", "no_changes", "failed", "cancelled"}
        running = self.state == "running"
        if (
            running != (self.lease_token is not None)
            or running != (self.lease_expires_at is not None)
            or terminal != (self.available_at is None)
            or self.updated_at < self.created_at
            or (self.stage == "complete") != terminal
            or (
                self.state == "ready"
                and (self.verified_fingerprint is None or self.candidate_fingerprint is None)
            )
            or (
                running
                and (
                    self.available_at != self.lease_expires_at
                    or self.lease_expires_at is None
                    or self.lease_expires_at <= self.updated_at
                )
            )
            or (self.state == "failed" and self.reason is None)
            or len(schedule_canonical(self).encode()) > 16384
            or len(schedule_canonical(self.request).encode()) > 8192
            or len(canonical(self.progress).encode()) > 8192
        ):
            raise ValueError("Correction progress differs from its finite stage and lease")
        return self


class ReportCorrectionChoice(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    expected_current: ReportVersionReference | None
    action: Literal["use_revision", "use_shared_candidate", "use_original_day", "use_original_week"]
    day: date | None = None
    work_id: UUID | None = None
    expected_verified_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    candidate_fingerprint: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def explicit_action(self) -> "ReportCorrectionChoice":
        selected = self.action == "use_revision"
        if (
            (self.day is None) != (self.action in {"use_original_week", "use_shared_candidate"})
            or (self.candidate_fingerprint is not None) != (self.action == "use_shared_candidate")
            or (self.work_id is not None) != selected
            or (self.expected_verified_fingerprint is not None) != selected
        ):
            raise ValueError("Report selection requires one explicit day or complete-week revert")
        return self


class SelectedReportDay(AccessContract):
    day: date
    work_id: UUID
    revision_id: UUID
    verified_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class StoredReportPublication(AccessContract):
    id: UUID
    namespace: IdentityNamespace
    revision: int = Field(ge=1, le=9223372036854775807, strict=True)
    request: ReportCorrectionChoice
    definition_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    week: date
    selected_days: tuple[SelectedReportDay, ...] = Field(max_length=7)
    shared_days: tuple[PublishedSharedDay, ...] = Field(
        default=(), max_length=7, exclude_if=lambda v: not v
    )
    report: WeeklyFromDaily
    command_id: UUID
    published_by: UUID
    request_id: str = Field(min_length=1, max_length=128)
    published_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    usage_ledger_changed: Literal[False] = False

    @field_validator("published_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @property
    def reference(self) -> ReportVersionReference:
        return ReportVersionReference(id=self.id, fingerprint=self.fingerprint)

    def content_fingerprint(self) -> str:
        return schedule_fingerprint(
            "report_revision_publication", schedule_canonical(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def selected_sources(self) -> "StoredReportPublication":
        days = tuple(day.day for day in self.selected_days)
        shared = tuple(d.source.day for d in self.shared_days)
        if (
            shared != tuple(sorted(set(shared)))
            or any(d.source not in self.report.days for d in self.shared_days)
            or self.week != self.report.query.week
            or self.week.weekday() != 0
            or self.report.missing_days
            or self.report.end_at > self.published_at
            or self.report.fingerprint != self.report.content_fingerprint()
            or days != tuple(sorted(set(days)))
            or any(day not in {source.day for source in self.report.days} for day in days)
            or (self.revision == 1) != (self.request.expected_current is None)
            or self.id != uuid5(self.command_id, "aris.nova.report-publication")
            or self.fingerprint != self.content_fingerprint()
            or len(schedule_canonical(self).encode()) > MAX_CORRECTION_PUBLICATION_BYTES
        ):
            raise ValueError("Published correction differs from its closed week and exact choices")
        return self
