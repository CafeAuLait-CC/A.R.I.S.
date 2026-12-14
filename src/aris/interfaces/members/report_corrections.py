"""Administrator report correction previews over the existing authenticated read route."""

from datetime import date, timedelta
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
    PacketSequence,
    PrepareReportCorrection,
    ReportCorrectionChoice,
    ReportCorrectionWork,
    ReportLedgerChangeQuery,
    ReportLedgerChanges,
    ReportVersionReference,
    SealReportSharedDay,
    SharedReportDay,
    SharedReportRange,
    StoredReportPublication,
)
from aris.modules.nova.report_publication_service import ReportPublicationService
from aris.modules.nova.shared_day_source_locator import SharedDaySourceLocator
from aris.modules.nova.shared_week_candidates import SharedWeekCandidateService

CORRECTION_MEDIA_TYPE = "application/vnd.aris.report-corrections+json"


def _amount(microseconds: int, *, signed: bool = False) -> str:
    scale, unit = (
        (1_000_000, "秒") if abs(microseconds) < 3_600_000_000 else (3_600_000_000, "小时")
    )
    value = microseconds / scale
    amount = f"{value:+,.3f}" if signed else f"{value:,.3f}"
    return f"{amount} GPU {unit}"


class CorrectionPortalInput(AccessContract):
    action: Literal[
        "status",
        "ledger_changes",
        "prepare",
        "shared_day_sources",
        "prepare_shared_seal",
        "prepare_shared_review",
        "prepare_publication",
        "prepare_cancellation",
    ]
    query: dict[str, JsonValue]


class CorrectionStatusInput(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    before_revision: int | None = Field(default=None, ge=1)


class SharedReviewInput(AccessContract):
    plan_id: UUID
    original: ReportVersionReference
    selected: ReportVersionReference


class SharedRangeView(AccessContract):
    first_seq: PacketSequence
    last_seq: PacketSequence
    start_at: AwareDatetime
    end_at: AwareDatetime
    cell_count: int


class SharedDayRangesView(AccessContract):
    node_id: str
    ranges: tuple[SharedRangeView, ...]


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
    selected: bool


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
    shared_review_available: bool
    shared_candidate_fingerprint: str | None
    works: tuple[CorrectionWorkView, ...]
    history: tuple[ReportPublicationView, ...]
    next_before_revision: int | None


class PreparedReportChange(AccessContract):
    node_id: str
    command: Literal[
        "usage.prepare_report_correction",
        "usage.publish_report_correction",
        "usage.cancel_report_correction",
        "usage.review_shared_week",
        "usage.seal_shared_day",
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
        selected_days=tuple(
            sorted(
                {day.day for day in value.selected_days}
                | {day.source.day for day in value.shared_days}
            )
        ),
    )


class ReportCorrectionPortal:
    def __init__(self, login: LoginSessionService, publication: ReportPublicationService) -> None:
        if login.namespace != publication.sources.namespace:
            raise ValueError("Report corrections require the same portal login workspace")
        publication.work.require_writer()
        self.login, self.publication = login, publication
        self.work, self.sources = publication.work, publication.sources
        self.shared = SharedWeekCandidateService(self.sources)
        self.shared_days = SharedDaySourceLocator(self.sources)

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
    ) -> CorrectionWorkspaceView | PreparedReportChange | SharedDayRangesView | ReportLedgerChanges:
        with self.work.sessions() as db:
            transaction_budget(db, 100, 2000, 6000)
            if request.action == "ledger_changes":
                return self.sources.ledger_changes_in_transaction(
                    db, actor, ReportLedgerChangeQuery.model_validate(request.query)
                )
            if request.action == "shared_day_sources":
                scope_day = SharedReportDay.model_validate(request.query)
                ranges = self.shared_days.locate_in_transaction(
                    db,
                    actor,
                    scope_day.plan_id,
                    scope_day.original,
                    scope_day.selected,
                    scope_day.day,
                )
                return SharedDayRangesView(
                    node_id=self.sources.definition(scope_day.plan_id).calendar.scope.id,
                    ranges=tuple(
                        SharedRangeView(
                            first_seq=r.request.first_seq,
                            last_seq=r.request.last_seq,
                            start_at=r.start_at,
                            end_at=r.end_at,
                            cell_count=r.cell_count,
                        )
                        for r in ranges
                    ),
                )
            if request.action == "prepare_shared_seal":
                selection = SharedReportRange.model_validate(request.query)
                proof = self.shared_days.preview_in_transaction(
                    db,
                    actor,
                    selection.plan_id,
                    selection.original,
                    selection.selected,
                    selection.day,
                    selection.first_seq,
                    selection.last_seq,
                )
                scope = self.sources.definition(selection.plan_id).calendar.scope
                params = SealReportSharedDay(
                    plan_id=selection.plan_id,
                    original=selection.original,
                    selected=selection.selected,
                    day=selection.day,
                    first_seq=proof.request.first_seq,
                    last_seq=proof.request.last_seq,
                    expected_evidence_fingerprint=proof.fingerprint,
                )
                duration = sum(
                    (s.end_at - s.start_at) // timedelta(microseconds=1)
                    for s in proof.intervals
                    if s.confirmed_members
                )
                return PreparedReportChange(
                    node_id=scope.id,
                    scope=scope.model_dump(mode="json"),
                    command="usage.seal_shared_day",
                    parameters=params.model_dump(mode="json"),
                    title="保存共享时段来源",
                    lines=(
                        f"{scope.id} · {selection.day} · {len(proof.original_cells)} 个共享时段",
                        f"核实有成员驻留的设备时间：{_amount(duration)}",
                        "保存后可核对整周的用量差异，再决定是否采用。",
                    ),
                )
            if request.action == "status":
                query = CorrectionStatusInput.model_validate(request.query)
                view = self.work.workspace_in_transaction(
                    db, actor, query.plan_id, query.original, before_revision=query.before_revision
                )
                plan, original, current = view.definition, view.original, view.current
                selected_work_ids = (
                    {day.work_id for day in current.selected_days} if current else set()
                )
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
                            selected=value.request.id in selected_work_ids,
                        )
                    )
                review_available, fingerprint = self.shared.availability_in_transaction(
                    db,
                    actor,
                    plan.id,
                    query.original,
                    current.reference if current else query.original,
                )
                return CorrectionWorkspaceView(
                    plan_id=plan.id,
                    original=query.original,
                    node_id=plan.calendar.scope.id,
                    week=original.week,
                    days=tuple(day.day for day in original.report.days),
                    current=publication_view(current) if current else None,
                    shared_review_available=review_available,
                    shared_candidate_fingerprint=fingerprint,
                    works=tuple(works),
                    history=tuple(publication_view(v) for v in view.history),
                    next_before_revision=view.next_before_revision,
                )
            if request.action == "prepare_shared_review":
                review = SharedReviewInput.model_validate(request.query)
                projection, revisions = self.shared.reader.review_material_in_transaction(
                    db, actor, review.plan_id, review.original, review.selected
                )
                plan = self.sources.definition(review.plan_id)
                day_totals = []
                for revision in revisions:
                    verified = revision.verified_microseconds
                    shared = verified - revision.selected_verified_microseconds
                    day_totals.append(
                        f"{revision.selected.day} · 已核实 {_amount(verified)}，"
                        f"其中共享记录确认 {_amount(shared)}"
                    )
                return PreparedReportChange(
                    node_id=plan.calendar.scope.id,
                    command="usage.review_shared_week",
                    parameters={
                        **review.model_dump(mode="json"),
                        "expected_projection_fingerprint": projection.fingerprint,
                    },
                    scope=plan.calendar.scope.model_dump(mode="json"),
                    title="保存共享用量核对结果",
                    lines=(
                        f"{plan.calendar.scope.id} · {projection.query.week} 起自然周",
                        *day_totals,
                        "每位成员按驻留时间计量，同一张卡的重叠时段在节点合计中只计一次。",
                        "保存后可在本页选择是否将结果用于正式周报。",
                    ),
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
            previous_shared = current.shared_days if current else ()
            shared_delta = sum(day.verified_delta(None) for day in preview.shared_days) - sum(
                day.verified_delta(None) for day in previous_shared
            )
            shared_dates = {d.source.day for d in preview.shared_days}
            changed_dates = {d.day for d in selected} | shared_dates
            if choice.action == "use_shared_candidate":
                previous = {d.source.day: d.revision_fingerprint for d in previous_shared}
                updated = [
                    str(d.source.day)
                    for d in preview.shared_days
                    if previous.get(d.source.day) != d.revision_fingerprint
                ]
                description = "采用共享 GPU 归属：" + "、".join(updated)
            elif choice.action == "use_revision":
                description = f"采用 {choice.day} 的核实结果"
            elif choice.action == "use_original_week":
                description = "恢复原始周报"
            else:
                description = f"恢复 {choice.day} 的原始结果"
            verified_delta = (
                candidate.verified_usage_microseconds
                - baseline.verified_usage_microseconds
                + shared_delta
            )
            difference = _amount(verified_delta, signed=True)
            return PreparedReportChange(
                node_id=plan.calendar.scope.id,
                command="usage.publish_report_correction",
                parameters=choice.model_dump(mode="json"),
                scope=plan.calendar.scope.model_dump(mode="json"),
                title="确认共享 GPU 用量"
                if choice.action == "use_shared_candidate"
                else "确认报告修订",
                lines=(
                    plan.calendar.scope.id + " · " + original.week.isoformat() + " 起自然周",
                    description,
                    f"节点已核实用量变化 {difference}。本周共修订 {len(changed_dates)} 天。",
                    *(
                        ("每位成员各自计入驻留时间，节点对同一张卡的重叠时段只计一次。",)
                        if choice.action == "use_shared_candidate"
                        else ()
                    ),
                ),
            )

    @staticmethod
    def _work_view(
        value: ReportCorrectionWork,
        recorded: int | None,
        coverage: Literal["complete", "partial", "unknown"] | None,
        can_stop: bool,
        *,
        selected: bool,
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
            selected=selected,
        )
