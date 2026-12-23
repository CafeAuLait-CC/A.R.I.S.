"""Session-authenticated policy workspace, using existing typed domain services."""

from time import monotonic
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, ValidationError, model_validator
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest
from aris.core.access.sessions import LoginSessionService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.interfaces.policy.drafts import PolicyDraftInput
from aris.interfaces.policy.history import (
    PolicyHistoricalUsage,
    PolicyHistoryReviewInput,
    PolicyHistoryWindowsInput,
)
from aris.modules.nova.current_policy_usage import (
    CurrentPolicyUsageQuery,
    CurrentPolicyUsageService,
    CurrentUsageNode,
)
from aris.modules.nova.policy_approval_schemas import (
    ApprovePolicySource,
    PolicyApprovalListQuery,
)
from aris.modules.nova.policy_catalog_schemas import (
    PolicySourceListQuery,
    PolicySourceReference,
    RecordPolicyDraft,
)
from aris.modules.nova.policy_catalog_service import DRAFT_PERMISSION, GLOBAL_SCOPE
from aris.modules.nova.policy_enforcement_schemas import (
    ConfigurePolicyEnforcement,
    PolicyEnforcementQuery,
    PolicyEnforcementRuntime,
)
from aris.modules.nova.policy_enforcement_service import PolicyEnforcementService
from aris.modules.nova.policy_enforcement_support import validate_enforcement_runtime
from aris.modules.nova.policy_history_record_schemas import (
    HistoricalReviewListQuery,
    RecordHistoricalPolicyReview,
)
from aris.modules.nova.policy_publication_schemas import (
    PolicyPublicationQuery,
    PolicyPublicationRequirements,
    PublishPolicy,
)
from aris.modules.nova.policy_publication_service import PolicyPublicationService
from aris.modules.nova.policy_review import policy_difference
from aris.modules.nova.policy_schemas import (
    GpuAllocationPolicy,
    IdleReclaim,
    LimitedQuota,
    PolicyContract,
    PolicyName,
    QuotaLimit,
)
from aris.modules.nova.policy_source import compile_policy, parse_policy_source
from aris.modules.nova.quota_settings_schemas import (
    QuotaSettingsHistoryQuery,
    QuotaSettingsQuery,
    UpdateQuotaSettings,
)
from aris.modules.nova.quota_settings_service import QuotaSettingsService

POLICY_MEDIA_TYPE = "application/vnd.aris.policy+json"


def _quota_amount(limit: QuotaLimit) -> str:
    return f"{limit.gpu_seconds / 3600:g} GPU 小时" if isinstance(limit, LimitedQuota) else "不限额"


def _idle_label(rule: IdleReclaim) -> str:
    if rule.mode == "disabled":
        return "关闭"
    return f"空闲 {rule.observation_seconds // 60} 分钟后提醒，宽限 {rule.grace_seconds // 60} 分钟"


class PortalPolicyConfig(PolicyContract):
    names: tuple[PolicyName, ...] = Field(min_length=1, max_length=32)
    publication: PolicyPublicationRequirements
    initial_source: GpuAllocationPolicy | None = None
    current_usage_nodes: tuple[CurrentUsageNode, ...] = Field(default=(), max_length=8)
    enforcement_runtime: PolicyEnforcementRuntime | None = None

    @model_validator(mode="after")
    def one_boundary(self) -> "PortalPolicyConfig":
        if len(set(self.names)) != len(self.names) or (
            self.initial_source is not None and self.initial_source.metadata.name not in self.names
        ):
            raise ValueError("policy workspace names must be unique and contain its initial draft")
        configured = {node.node_id: node for node in self.publication.review.approval.history.nodes}
        if self.enforcement_runtime is not None:
            runtime = validate_enforcement_runtime(self.enforcement_runtime)
            if (
                runtime.namespace != self.publication.review.namespace
                or self.names != (runtime.name,)
                or runtime.nodes != self.current_usage_nodes
            ):
                raise ValueError("Formal policy workspace must bind the same node methods and name")
        if len({node.node_id for node in self.current_usage_nodes}) != len(
            self.current_usage_nodes
        ) or any(
            node.node_id not in configured
            or not node.accepts_historical_timing(
                configured[node.node_id].expected_timing_fingerprint
            )
            for node in self.current_usage_nodes
        ):
            raise ValueError("Current usage methods must match the workspace's historical nodes")
        return self


class PortalPolicyInput(PolicyContract):
    action: Literal[
        "status",
        "catalog",
        "detail",
        "validate_draft",
        "windows",
        "prepare_history",
        "history_records",
        "prepare_approval",
        "approvals",
        "publications",
        "prepare_publication",
        "current_usage",
        "enforcements",
        "prepare_enforcement",
        "quota_settings",
        "prepare_quota_settings",
        "quota_settings_history",
    ]
    query: dict[str, JsonValue] = Field(default_factory=dict)


class PolicyPublicationHistoryInput(PolicyContract):
    name: PolicyName
    before_revision: int | None = Field(default=None, ge=1, strict=True)
    limit: int = Field(default=10, ge=1, le=50, strict=True)


class PolicySourceDetailInput(PolicyContract):
    reference: PolicySourceReference
    expected_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class PreparedPolicyChange(PolicyContract):
    command: Literal[
        "policy.record_draft",
        "policy.record_historical_review",
        "policy.approve_source",
        "policy.publish_shadow",
        "policy.configure_enforcement",
        "policy.update_quota_settings",
    ]
    parameters: dict[str, JsonValue] = Field(repr=False)
    title: str
    lines: tuple[str, ...]


class PortalPolicyStatus(PolicyContract):
    names: tuple[str, ...]
    nodes: tuple[str, ...]
    can_approve: bool
    can_publish: bool
    approval_requirements_fingerprint: str
    publication_requirements_fingerprint: str
    implementation_ref: str
    minimum_approvers: int
    current_usage_available: bool = False
    enforcement_requirements_fingerprint: str | None = None
    initial_source: GpuAllocationPolicy | None = None
    mode: Literal["shadow"] = "shadow"


class PortalPolicySurface:
    def __init__(
        self,
        login: LoginSessionService,
        config: PortalPolicyConfig,
        history: PolicyHistoricalUsage,
        publications: PolicyPublicationService,
        *,
        current_usage: CurrentPolicyUsageService | None = None,
        enforcement: PolicyEnforcementService | None = None,
        quota_settings: QuotaSettingsService | None = None,
    ) -> None:
        if (
            login.namespace != config.publication.review.namespace
            or publications.requirements != config.publication
        ):
            raise ValueError("policy workspace requires matching login and publication boundaries")
        if history.nodes != publications.reviews.approvals.history.configuration.nodes:
            raise ValueError("policy workspace historical methods differ")
        self.login, self.config, self.history, self.publications = (
            login,
            config,
            history,
            publications,
        )
        self.catalog = publications.catalog
        self.approvals = publications.reviews.approvals
        self.records = self.approvals.history
        if (current_usage is None) != (not config.current_usage_nodes) or (
            current_usage is not None and current_usage.publications is not publications
        ):
            raise ValueError("Current usage requires the same configured shadow channel")
        self.current_usage = current_usage
        if (enforcement is None) != (config.enforcement_runtime is None) or (
            enforcement is not None
            and (
                enforcement.publications is not publications
                or enforcement.requirements.runtime != config.enforcement_runtime
            )
        ):
            raise ValueError("Formal policy requires the configured workspace source and runtime")
        self.enforcement = enforcement
        if quota_settings is not None and (
            quota_settings.catalog is not self.catalog
            or quota_settings.runtime != config.enforcement_runtime
        ):
            raise ValueError("Quota settings must share the configured source and runtime")
        self.quota_settings = quota_settings

    def _permission(self, db: Session, actor: ActorContext, name: str) -> bool:
        try:
            self.catalog.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=actor.actor_id,
                    permission=name,
                    scope=GLOBAL_SCOPE,
                ),
            )
        except DomainError as error:
            if error.code != "PERMISSION_DENIED":
                raise
            return False
        return True

    def available(self, actor: ActorContext) -> bool:
        with self.catalog.sessions() as db, db.no_autoflush:
            transaction_budget(db, 100, 1000, 3000)
            return self._permission(db, actor, DRAFT_PERMISSION)

    def _name(self, name: str) -> None:
        if name not in self.config.names:
            raise DomainError("PERMISSION_DENIED", "Policy name is outside this workspace", 403)

    def _status(self, actor: ActorContext) -> PortalPolicyStatus:
        with self.catalog.sessions() as db, db.no_autoflush:
            transaction_budget(db, 100, 1000, 3000)
            self.catalog.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=actor.actor_id, permission=DRAFT_PERMISSION, scope=GLOBAL_SCOPE
                ),
            )
            return PortalPolicyStatus(
                names=self.config.names,
                nodes=self.history.accessible_nodes(db, actor),
                can_approve=self._permission(db, actor, "policy.approve"),
                can_publish=self._permission(db, actor, "policy.publish"),
                approval_requirements_fingerprint=self.approvals.requirements.fingerprint,
                publication_requirements_fingerprint=self.config.publication.fingerprint,
                implementation_ref=self.records.configuration.implementation_ref,
                minimum_approvers=self.config.publication.review.minimum_distinct_approvers,
                current_usage_available=self.current_usage is not None
                and self._permission(db, actor, "policy.publish"),
                enforcement_requirements_fingerprint=self.enforcement.requirements.fingerprint
                if self.enforcement is not None
                else None,
                initial_source=compile_policy(self.config.initial_source).source
                if self.config.initial_source is not None
                else None,
            )

    def read(self, token: str, request_id: str, payload: dict[str, JsonValue]) -> BaseModel:
        started = monotonic()
        try:
            request = PortalPolicyInput.model_validate(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Invalid policy workspace request", 422) from None
        current = self.login.current(token)
        actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
        if not self.available(actor):
            raise DomainError("PERMISSION_DENIED", "Policy workspace access is unavailable", 403)
        try:
            result = self._read(actor, request)
        except (ValidationError, UnicodeError):
            raise DomainError(
                "VALIDATION_ERROR", "Invalid policy workspace parameters", 422
            ) from None
        after = self.login.current(token)
        if (
            after.principal.user_id != actor.actor_id
            or after.subject != current.subject
            or not self.available(actor)
        ):
            raise DomainError("PERMISSION_DENIED", "Policy workspace identity changed", 403)
        if monotonic() - started >= 8:
            raise DomainError(
                "RETRYABLE_DATABASE_ERROR", "Policy workspace read budget exceeded", 503
            )
        return result

    def _read(self, actor: ActorContext, request: PortalPolicyInput) -> BaseModel:
        data, action = request.query, request.action
        if action in {"quota_settings", "prepare_quota_settings", "quota_settings_history"}:
            if self.quota_settings is None:
                raise DomainError("NOT_FOUND", "Quota settings are not configured", 404)
            if action == "quota_settings":
                # The portal presents the first configured policy. A named
                # read still requires the exact validated, allowed name.
                settings_query = QuotaSettingsQuery.model_validate(
                    data or {"name": self.config.names[0]}
                )
                self._name(settings_query.name)
                return self.quota_settings.read(actor, settings_query.name)
            if action == "quota_settings_history":
                history_query = QuotaSettingsHistoryQuery.model_validate(data)
                self._name(history_query.name)
                return self.quota_settings.history(actor, history_query)
            update = UpdateQuotaSettings.model_validate(data)
            self._name(update.name)
            settings_preview = self.quota_settings.preview(actor, update)
            if not settings_preview.changed:
                return settings_preview
            before = {row.node_id: row.limit for row in settings_preview.before.limits}
            lines = tuple(
                f"{row.node_id}：{_quota_amount(before[row.node_id])} → "
                f"{_quota_amount(row.limit)} / 人 / 自然周"
                for row in update.values.limits
                if row.limit != before[row.node_id]
            )
            if update.values.reservation != settings_preview.before.reservation:
                rule = update.values.reservation
                lines += (
                    f"最长预约 {rule.max_duration_seconds / 3600:g} 小时；"
                    f"至少提前 {rule.min_notice_seconds / 60:g} 分钟；"
                    f"最远提前 {rule.max_advance_seconds / 86400:g} 天；"
                    f"最多并发 {rule.max_concurrent_gpus} 张 GPU。",
                )
            idle = update.values.idle_reclaim
            previous_idle = settings_preview.before.idle_reclaim
            if idle is not None and previous_idle is not None and idle != previous_idle:
                lines += (f"空闲自动释放：{_idle_label(previous_idle)} → {_idle_label(idle)}",)
                if idle.mode == "enabled":
                    lines += (
                        "仅适用于规则生效后开始的预约。Slack 提醒后，"
                        "宽限期内持续空闲且未回应，才释放该卡的剩余预约。",
                        "有 GPU 进程、监控异常或提醒发送失败时不自动释放。",
                    )
            return PreparedPolicyChange(
                command="policy.update_quota_settings",
                parameters=update.model_dump(mode="json"),
                title="保存并生效配额规则",
                lines=lines
                + ("确认后直接生效。新建和延长预约按新额度核对，不预扣时长，不停止 GPU 程序。",),
            )
        if action == "status":
            if data:
                raise DomainError("VALIDATION_ERROR", "Unexpected policy status parameters", 422)
            return self._status(actor)
        if action == "catalog":
            query = PolicySourceListQuery.model_validate(data)
            self._name(query.name)
            return self.catalog.sources(actor, query)
        if action == "detail":
            detail = PolicySourceDetailInput.model_validate(data)
            self._name(detail.reference.name)
            result = self.catalog.exact(actor, detail.reference)
            if result.fingerprint != detail.expected_fingerprint:
                raise DomainError("CONFLICT", "Policy source fingerprint changed", 409)
            return result
        if action == "validate_draft":
            draft = PolicyDraftInput.model_validate(data)
            compiled = compile_policy(parse_policy_source(draft.source_text.encode()))
            self._name(compiled.source.metadata.name)
            difference = None
            if draft.base is not None:
                self._name(draft.base.name)
                original = self.catalog.exact(actor, draft.base)
                if original.fingerprint != draft.expected_base_fingerprint:
                    raise DomainError("CONFLICT", "Draft base fingerprint changed", 409)
                if original.source.metadata.name != compiled.source.metadata.name:
                    raise DomainError("CONFLICT", "Draft base refers to another policy name", 409)
                difference = policy_difference(compile_policy(original.source), compiled)
            draft_value = RecordPolicyDraft(source=compiled.source, reason=draft.reason)
            return PreparedPolicyChange(
                command="policy.record_draft",
                parameters=draft_value.model_dump(mode="json"),
                title="保存策略草稿",
                lines=(
                    f"{compiled.source.metadata.name} · 版本 {compiled.source.metadata.version}",
                    "保存后仍需审核与选择试运行；当前预约规则不变。",
                    f"与基准相比有 {len(difference.changes)} 项差异。"
                    if difference is not None
                    else "保存第一个可审阅版本。",
                ),
            )
        if action == "windows":
            return self.history.windows(actor, PolicyHistoryWindowsInput.model_validate(data))
        if action == "prepare_history":
            sample = PolicyHistoryReviewInput.model_validate(data)
            self._name(sample.reference.name)
            if sample.assumed_roles:
                raise DomainError("VALIDATION_ERROR", "Approval samples cannot assume roles", 422)
            view = self.history.review(actor, sample, self.records.configuration.implementation_ref)
            domain_query = self.history.query(actor, sample)
            history_value = RecordHistoricalPolicyReview(
                query=domain_query,
                expected_implementation_ref=view.implementation_ref,
                expected_context_fingerprint=view.context_fingerprint,
                reason="Historical sample reviewed from the member policy workspace.",
            )
            return PreparedPolicyChange(
                command="policy.record_historical_review",
                parameters=history_value.model_dump(mode="json"),
                title="保存审核样本",
                lines=(
                    f"{sample.node_id} · {sample.reference.name} 版本 {sample.reference.version}",
                    "样本覆盖："
                    + {"complete": "完整", "partial": "部分覆盖", "unknown": "未知"}[
                        view.evidence.coverage
                    ],
                    "历史额度评估："
                    + {
                        "within_limit": "在额度内",
                        "exhausted": "达到额度",
                        "unlimited": "不限额",
                        "not_evaluated": "样本不足以评估整周额度",
                    }[view.assessment.state],
                    "只保存本人固定历史样本，不批准或发布策略。",
                ),
            )
        if action == "history_records":
            records = HistoricalReviewListQuery.model_validate(data)
            self._name(records.source.name)
            return self.records.list(actor, records)
        if action == "prepare_approval":
            approve = ApprovePolicySource.model_validate(data)
            self._name(approve.source.name)
            approval_preview = self.approvals.preview(actor, approve)
            roles = self.publications.catalog.exact(
                actor, approve.source
            ).source.spec.role_overrides
            return PreparedPolicyChange(
                command="policy.approve_source",
                parameters=approve.model_dump(mode="json"),
                title="批准此策略草稿",
                lines=(
                    f"{approve.source.name} · 版本 {approve.source.version}",
                    "审核节点："
                    + "、".join(item.reference.node_id for item in approval_preview.samples),
                    "只追加本人的批准；试运行版本仍需明确选择。",
                    *(
                        (
                            "角色例外按当前全局绑定取最高优先级；样本只核对基础配额，不推定历史角色。",
                        )
                        if roles
                        else ()
                    ),
                ),
            )
        if action == "approvals":
            approvals = PolicyApprovalListQuery.model_validate(data)
            self._name(approvals.source.name)
            return self.approvals.list(actor, approvals)
        if action == "publications":
            history = PolicyPublicationHistoryInput.model_validate(data)
            self._name(history.name)
            return self.publications.history(
                actor, history.name, before=history.before_revision, limit=history.limit
            )
        if action == "enforcements":
            history = PolicyPublicationHistoryInput.model_validate(data)
            self._name(history.name)
            if self.enforcement is None:
                raise DomainError("NOT_FOUND", "Formal policy is not configured", 404)
            return self.enforcement.history(
                actor, history.name, before=history.before_revision, limit=history.limit
            )
        if action == "prepare_enforcement":
            choice = PolicyEnforcementQuery.model_validate(data)
            self._name(choice.name)
            if self.enforcement is None:
                raise DomainError("NOT_FOUND", "Formal policy is not configured", 404)
            preview = self.enforcement.preview(actor, choice)
            if preview.review is not None and preview.review.outcome != "minimum_met":
                raise DomainError(
                    "POLICY_REVIEW_INCOMPLETE", "Required current approvals are not met", 409
                )
            value = ConfigurePolicyEnforcement(
                **choice.model_dump(mode="json"),
                expected_review_fingerprint=preview.review.fingerprint
                if preview.review is not None
                else None,
            )
            return PreparedPolicyChange(
                command="policy.configure_enforcement",
                parameters=value.model_dump(mode="json"),
                title="启用正式配额规则" if choice.enabled else "停用正式配额规则",
                lines=(
                    f"{choice.name} · 版本 {choice.source.version}"
                    if choice.source is not None
                    else choice.name,
                    (
                        "新建及延长预约将核对实际 GPU 用量与每周额度。"
                        if choice.enabled
                        else "新建及延长预约停止核对正式用量配额；时段、维护和并发上限仍适用。"
                    ),
                    (
                        "按预约开始所在周核对，本周用满仍可预约下一周。"
                        if choice.quota_period_basis == "reservation_start_week"
                        else "按操作时的当前自然周核对。"
                    )
                    if choice.enabled
                    else "停用记录和原预约的创建依据会保留。",
                    "不预扣预约时长，不修改旧预约或停止 GPU 上的程序。",
                ),
            )
        if action == "current_usage":
            current_query = CurrentPolicyUsageQuery.model_validate(data)
            self._name(current_query.name)
            if self.current_usage is None:
                raise DomainError("NOT_FOUND", "Current usage is not configured", 404)
            return self.current_usage.read(actor, current_query)
        publication = PolicyPublicationQuery.model_validate(data)
        self._name(publication.source.name)
        publication_preview = self.publications.preview(actor, publication)
        if publication_preview.review.outcome != "minimum_met":
            raise DomainError(
                "POLICY_REVIEW_INCOMPLETE", "Required current approvals are not met", 409
            )
        publication_value = PublishPolicy(
            **publication.model_dump(mode="json"),
            expected_review_fingerprint=publication_preview.review.fingerprint,
            reason="Shadow policy selected from the member policy workspace.",
        )
        return PreparedPolicyChange(
            command="policy.publish_shadow",
            parameters=publication_value.model_dump(mode="json"),
            title="回退试运行版本" if publication.rollback_to else "选择试运行版本",
            lines=(
                f"{publication.source.name} · 版本 {publication.source.version}",
                "已满足 "
                + str(self.config.publication.review.minimum_distinct_approvers)
                + " 位当前审核人的要求。",
                "试运行不会更改当前预约、扣减配额或停止 GPU 程序。",
            ),
        )
