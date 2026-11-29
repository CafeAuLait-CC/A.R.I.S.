"""Administrator report correction previews over the existing authenticated read route."""

from datetime import date
from time import monotonic
from typing import Literal, cast
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.nova.report_correction_schemas import (
    CancelReportCorrection,
    CorrectionState,
    PrepareReportCorrection,
    ReportCorrectionChoice,
    ReportCorrectionWork,
    ReportVersionReference,
    StoredReportPublication,
)
from aris.modules.nova.report_publication_service import ReportPublicationService

CORRECTION_MEDIA_TYPE = "application/vnd.aris.report-corrections+json"


class CorrectionPortalInput(AccessContract):
    action: Literal["status", "prepare", "prepare_publication", "prepare_cancellation"]
    query: dict[str, JsonValue]


class CorrectionStatusInput(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    before_revision: int | None = Field(default=None, ge=1)


class CorrectionWorkView(AccessContract):
    id: UUID
    day: date
    state: CorrectionState
    updated_at: AwareDatetime
    reason: str | None
    verified_fingerprint: str | None
    recorded_microseconds: int | None
    coverage: Literal["complete", "partial", "unknown"] | None
    state_fingerprint: str
    can_stop: bool


class ReportPublicationView(AccessContract):
    reference: ReportVersionReference
    revision: int
    published_at: AwareDatetime
    selected_days: tuple[date, ...]


class CorrectionWorkspaceView(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    node_id: str
    week: date
    days: tuple[date, ...]
    current: ReportPublicationView | None
    works: tuple[CorrectionWorkView, ...]
    history: tuple[ReportPublicationView, ...]
    next_before_revision: int | None


class PreparedReportChange(AccessContract):
    node_id: str
    command: Literal[
        "usage.prepare_report_correction",
        "usage.publish_report_correction",
        "usage.cancel_report_correction",
    ]
    parameters: dict[str, JsonValue]
    scope: dict[str, str]
    title: str
    lines: tuple[str, ...]


def publication_view(value: StoredReportPublication) -> ReportPublicationView:
    return ReportPublicationView(
        reference=value.reference,
        revision=value.revision,
        published_at=value.published_at,
        selected_days=tuple(day.day for day in value.selected_days),
    )


class ReportCorrectionPortal:
    def __init__(self, login: LoginSessionService, publication: ReportPublicationService) -> None:
        if login.namespace != publication.sources.namespace:
            raise ValueError("Report corrections require the same portal login workspace")
        publication.work.require_writer()
        self.login, self.publication = login, publication
        self.work, self.sources = publication.work, publication.sources

    def available_nodes(self, actor: ActorContext) -> tuple[str, ...]:
        nodes = sorted({plan.calendar.scope.id for plan in self.sources.plans.values()})
        allowed = []
        with self.work.sessions() as db:
            transaction_budget(db, 100, 1000, 3000)
            for node in nodes:
                try:
                    self.sources.require(db, actor, node)
                except DomainError as error:
                    if error.code != "PERMISSION_DENIED":
                        raise
                else:
                    allowed.append(node)
        return tuple(allowed)

    def read(self, token: str, request_id: str, payload: dict[str, JsonValue]) -> BaseModel:
        started = monotonic()
        try:
            request = CorrectionPortalInput.model_validate(payload)
            current = self.login.current(token)
            actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
            result = self._read(actor, request)
        except ValidationError:
            raise DomainError(
                "VALIDATION_ERROR", "Invalid report correction parameters", 422
            ) from None
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "Report correction identity changed", 403)
        with self.work.sessions() as db:
            transaction_budget(db, 100, 1000, 2000)
            self.sources.require(db, actor, result.node_id)
        if monotonic() - started >= 8:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Report correction read timed out", 503)
        return result

    def _read(
        self, actor: ActorContext, request: CorrectionPortalInput
    ) -> CorrectionWorkspaceView | PreparedReportChange:
        with self.work.sessions() as db:
            transaction_budget(db, 100, 2000, 6000)
            if request.action == "status":
                query = CorrectionStatusInput.model_validate(request.query)
                view = self.work.workspace_in_transaction(
                    db, actor, query.plan_id, query.original, before_revision=query.before_revision
                )
                plan, original, current = view.definition, view.original, view.current
                works = []
                for value in view.works:
                    amount = value.progress.get("candidate_recorded_microseconds")
                    coverage = value.progress.get("candidate_coverage")
                    works.append(
                        self._work_view(
                            value,
                            amount if type(amount) is int else None,
                            cast(Literal["complete", "partial", "unknown"], coverage)
                            if coverage in ("complete", "partial", "unknown")
                            else None,
                            self.work.can_stop_in_transaction(db, value, plan, original),
                        )
                    )
                return CorrectionWorkspaceView(
                    plan_id=plan.id,
                    original=query.original,
                    node_id=plan.calendar.scope.id,
                    week=original.week,
                    days=tuple(day.day for day in original.report.days),
                    current=publication_view(current) if current else None,
                    works=tuple(works),
                    history=tuple(publication_view(v) for v in view.history),
                    next_before_revision=view.next_before_revision,
                )
            if request.action == "prepare":
                prepare = PrepareReportCorrection.model_validate(request.query)
                plan, original = self.sources.original(db, actor, prepare.plan_id, prepare.original)
                current = self.sources.current(db, original)
                if (current.reference if current else None) != prepare.expected_current:
                    raise DomainError("CONFLICT", "The selected report changed; open it again", 409)
                if prepare.day not in {day.day for day in original.report.days}:
                    raise DomainError("NOT_FOUND", "Reporting day is unavailable", 404)
                return PreparedReportChange(
                    node_id=plan.calendar.scope.id,
                    command="usage.prepare_report_correction",
                    parameters=prepare.model_dump(mode="json"),
                    scope=plan.calendar.scope.model_dump(mode="json"),
                    title="准备报告修订",
                    lines=(
                        plan.calendar.scope.id + " · " + prepare.day.isoformat(),
                        "后台核对新增来源并准备独立结果，当前报告保持不变。",
                    ),
                )
            if request.action == "prepare_cancellation":
                cancellation = CancelReportCorrection.model_validate(request.query)
                work = self.work.cancellation_in_transaction(db, actor, cancellation)
                plan = self.sources.definition(cancellation.plan_id)
                return PreparedReportChange(
                    node_id=plan.calendar.scope.id,
                    command="usage.cancel_report_correction",
                    parameters=cancellation.model_dump(mode="json"),
                    scope=plan.calendar.scope.model_dump(mode="json"),
                    title="确认停止准备",
                    lines=(
                        plan.calendar.scope.id + " · " + work.request.day.isoformat(),
                        "停止这次未完成的准备，并释放其对原始资料的保护。",
                        "原始报告、已发布修订和使用账本保持不变；需要时可重新准备新任务。",
                    ),
                )
            choice = ReportCorrectionChoice.model_validate(request.query)
            preview = self.publication.preview_in_transaction(db, actor, choice)
            plan = self.sources.definition(choice.plan_id)
            current, original = preview.current, preview.original
            selected, days = preview.selected_days, preview.days
            if choice.action == "use_revision":
                day = next(day for day in days if day.day == choice.day)
                if self.sources.day_source(db, actor, plan, day).changed:
                    raise DomainError(
                        "REPORT_SOURCE_CHANGED", "New evidence arrived; prepare this day again", 409
                    )
            candidate = self.publication.assemble_in_transaction(db, actor, preview)
            baseline = current.report if current else original.report
            delta = (candidate.recorded_microseconds - baseline.recorded_microseconds) / 3600000000
            return PreparedReportChange(
                node_id=plan.calendar.scope.id,
                command="usage.publish_report_correction",
                parameters=choice.model_dump(mode="json"),
                scope=plan.calendar.scope.model_dump(mode="json"),
                title="确认报告修订",
                lines=(
                    plan.calendar.scope.id + " · " + original.week.isoformat() + " 起自然周",
                    (
                        "采用 " + str(choice.day) + " 的核实结果"
                        if choice.action == "use_revision"
                        else "恢复原始周报"
                        if choice.action == "use_original_week"
                        else "恢复 " + str(choice.day) + " 的原始结果"
                    ),
                    f"已记录用量变化 {delta:+.3f} GPU 小时；正式修订日期共 {len(selected)} 天。",
                    "保留原始报告和历史版本；不修改实际使用账本或配额。",
                ),
            )

    @staticmethod
    def _work_view(
        value: ReportCorrectionWork,
        recorded: int | None,
        coverage: Literal["complete", "partial", "unknown"] | None,
        can_stop: bool,
    ) -> CorrectionWorkView:
        return CorrectionWorkView(
            id=value.request.id,
            day=value.request.day,
            state=value.state,
            updated_at=value.updated_at,
            reason=value.reason,
            verified_fingerprint=value.verified_fingerprint,
            recorded_microseconds=recorded,
            coverage=coverage,
            state_fingerprint=value.state_fingerprint,
            can_stop=can_stop,
        )
