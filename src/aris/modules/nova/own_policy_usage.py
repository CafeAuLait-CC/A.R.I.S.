"""Members may read only their own selected-policy usage, never draft or audit history."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, TypeAdapter, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequirement, AccessScope, AuthorizedUsersQuery
from aris.core.access.service import AccessService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.current_coverage_progress import CurrentDayCoverageProgress
from aris.modules.lyra.current_period_schemas import CurrentPeriodCoverage
from aris.modules.nova.current_policy_usage import (
    CurrentPeriodReader,
    CurrentPolicyCatalogReader,
    CurrentPolicyUsageScope,
    CurrentPolicyUsageService,
    CurrentUsageNode,
    DayProgressReader,
    RecordedModelsReader,
)
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_catalog_repo import PolicyCatalogRepository
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference, PolicySourceView
from aris.modules.nova.policy_catalog_service import PolicyCatalogService
from aris.modules.nova.policy_enforcement_schemas import (
    PolicyEnforcementRuntime,
    StoredPolicyEnforcement,
)
from aris.modules.nova.policy_publication_repo import PolicyPublicationRepository
from aris.modules.nova.policy_publication_schemas import (
    StoredPolicyPublication,
    publication_summary,
)
from aris.modules.nova.policy_schemas import PolicyContract, PolicyName, QuotaLimit
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_units import PolicyTimeWindow
from aris.modules.nova.policy_usage_selection import (
    EnforcedUsageSelection,
    UsageSelection,
    UsageSelectionPage,
)
from aris.modules.nova.quota_settings_repo import ActiveQuotaRepository
from aris.modules.nova.quota_settings_schemas import StoredQuotaSettings
from aris.modules.nova.recorded_quota_balance import RecordedQuotaBalance


class OwnPolicyUsage(PolicyContract):
    assessment_scope: Literal["own_shadow_policy_usage", "own_formal_policy_usage"] = (
        "own_shadow_policy_usage"
    )
    mode: Literal["shadow", "enforced"] = "shadow"
    admission_authorized: Literal[False] = False
    quota_usage_available: Literal[False] = False
    remaining_gpu_seconds: None = None
    owner_id: UUID
    node_id: str
    source_name: PolicyName
    source_version: int | None = Field(default=None, ge=1)
    selection_revision: int | None = Field(default=None, ge=1)
    quota_role: PolicyName | None = None
    period: PolicyTimeWindow | None = None
    assessed_at: AwareDatetime
    limit: QuotaLimit | None = None
    recorded_weighted_gpu_seconds: ExactGpuSeconds | None = None
    day_progress: CurrentDayCoverageProgress | None = None
    period_coverage: CurrentPeriodCoverage | None = None
    recorded_balance: RecordedQuotaBalance | None = None
    state: Literal[
        "not_selected",
        "recorded_below_limit",
        "recorded_limit_reached",
        "unlimited",
        "not_evaluated",
    ]
    reason: str | None = Field(default=None, pattern=r"^[A-Z_]+$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def own_scope(self) -> "OwnPolicyUsage":
        missing = self.state == "not_selected"
        if (
            self.assessment_scope
            != ("own_formal_policy_usage" if self.mode == "enforced" else "own_shadow_policy_usage")
            or (self.mode == "enforced" and missing)
            or missing != (self.source_version is None)
            or missing != (self.selection_revision is None)
            or missing != (self.period is None)
            or (
                missing
                and any(
                    v is not None
                    for v in (
                        self.limit,
                        self.recorded_weighted_gpu_seconds,
                        self.day_progress,
                        self.period_coverage,
                        self.recorded_balance,
                        self.reason,
                        self.quota_role,
                    )
                )
            )
            or (
                self.period is not None
                and not self.period.start_at <= self.assessed_at < self.period.end_at
            )
            or (
                self.period_coverage is not None
                and (
                    self.period_coverage.query.node_id != self.node_id
                    or self.period_coverage.query.owner_id != self.owner_id
                    or self.period is None
                    or (self.period_coverage.query.start_at, self.period_coverage.query.end_at)
                    != (self.period.start_at, self.assessed_at)
                )
            )
            or (
                self.recorded_balance is not None
                and (
                    self.recorded_balance.owner_id != self.owner_id
                    or self.recorded_balance.node_id != self.node_id
                    or self.limit is None
                    or self.limit.kind != "limited"
                    or self.recorded_balance.limit_gpu_seconds != self.limit.gpu_seconds
                )
            )
            or (
                self.day_progress is not None
                and (
                    self.day_progress.query.node_id != self.node_id
                    or self.day_progress.query.at != self.assessed_at
                )
            )
            or self.fingerprint
            != approval_fingerprint("own_selected_policy_usage", self, exclude={"fingerprint"})
        ):
            raise ValueError("Own policy view differs from its fixed member and selected period")
        return self


class _OwnSelectedSource:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        name: str,
        node_id: str,
        actor_id: UUID,
        clock: Callable[[], datetime],
        runtime: PolicyEnforcementRuntime | None = None,
    ) -> None:
        self.sessions, self.namespace, self.name = sessions, namespace, name
        self.node_id, self.actor_id, self.clock = node_id, actor_id, clock
        self.access = AccessService(sessions)
        self.runtime = runtime

    @property
    def catalog(self) -> CurrentPolicyCatalogReader:
        return self

    def authorize(self, db: Session, actor: ActorContext) -> None:
        if actor.actor_id != self.actor_id:
            raise DomainError("PERMISSION_DENIED", "Own policy member differs", 403)
        people = self.access.permitted_users_in_transaction(
            db,
            AuthorizedUsersQuery(
                user_ids=(actor.actor_id,),
                provider=self.namespace.provider,
                namespace=self.namespace.namespace,
                requirements=(
                    AccessRequirement(
                        permission="usage.read_own", scope=AccessScope(type="node", id=self.node_id)
                    ),
                ),
            ),
        )
        if not people:
            raise DomainError(
                "PERMISSION_DENIED", "Own node usage is unavailable in this workspace", 403
            )

    def _current(
        self, db: Session, actor: ActorContext
    ) -> StoredPolicyPublication | StoredPolicyEnforcement | StoredQuotaSettings | None:
        self.authorize(db, actor)
        active = ActiveQuotaRepository(db).current(self.namespace.namespace, self.name)
        if active is not None and active.request.enabled:
            if (
                self.runtime is None
                or active.requirements.runtime != self.runtime
                or active.requirements.runtime.namespace != self.namespace
                or active.published_at > self.clock()
            ):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Formal quota configuration requires an update", 503
                )
            return active
        current = PolicyPublicationRepository(db).current(self.namespace.namespace, self.name)
        if current is not None and (
            current.requirements.review.namespace != self.namespace
            or current.published_at > self.clock()
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Selected policy workspace or clock differs", 503
            )
        return current

    def history(
        self, actor: ActorContext, name: str, *, before: int | None = None, limit: int = 10
    ) -> UsageSelectionPage:
        if name != self.name or before is not None or limit != 1:
            raise DomainError(
                "PERMISSION_DENIED", "Only this workspace's current policy is readable", 403
            )
        with self.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            transaction_budget(db, 100, 1000, 3000)
            current = self._current(db, actor)
            selected = self._selection(current)
            self.authorize(db, actor)
            return UsageSelectionPage(current=selected)

    @staticmethod
    def _selection(
        current: StoredPolicyPublication | StoredPolicyEnforcement | StoredQuotaSettings | None,
    ) -> UsageSelection | None:
        selected: UsageSelection | None
        if isinstance(current, (StoredPolicyEnforcement, StoredQuotaSettings)):
            assert current.request.source is not None
            assert current.request.expected_source_fingerprint is not None
            assert current.source_id is not None
            selected = EnforcedUsageSelection(
                reference=current.reference,
                revision=current.revision,
                source=current.request.source,
                source_fingerprint=current.request.expected_source_fingerprint,
                source_id=current.source_id,
                published_at=current.published_at,
            )
        else:
            selected = publication_summary(current) if current else None
        return selected

    def selected_source(
        self, actor: ActorContext, name: str
    ) -> tuple[UsageSelection, PolicySourceView] | None:
        if name != self.name:
            raise DomainError("PERMISSION_DENIED", "Own policy workspace differs", 403)
        with self.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            transaction_budget(db, 100, 1000, 3000)
            current = self._current(db, actor)
            selected = self._selection(current)
            result = (selected, self._source(db, selected)) if selected is not None else None
            self.authorize(db, actor)
            return result

    def exact(self, actor: ActorContext, reference: PolicySourceReference) -> PolicySourceView:
        result = self.selected_source(actor, self.name)
        if result is None or result[0].source != reference:
            raise DomainError("CONFLICT", "The selected policy changed; refresh this view", 409)
        return result[1]

    @staticmethod
    def _source(db: Session, selected: UsageSelection) -> PolicySourceView:
        record = PolicyCatalogRepository(db).exact(selected.source)
        if record is None:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Selected policy source is unavailable", 503
            )
        value = PolicyCatalogService._view(record)
        if (str(value.id), value.fingerprint) != (
            str(selected.source_id),
            selected.source_fingerprint,
        ) or value.created_at > selected.published_at:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Selected policy source binding differs", 503
            )
        return value


class OwnPolicyUsageService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        name: str,
        nodes: tuple[CurrentUsageNode, ...],
        usage: RecordedModelsReader,
        *,
        day_progress: DayProgressReader | None = None,
        period_coverage: CurrentPeriodReader | None = None,
        clock: Callable[[], datetime] | None = None,
        enforcement_runtime: PolicyEnforcementRuntime | None = None,
    ) -> None:
        self.sessions, self.namespace = sessions, namespace
        self.name = TypeAdapter(PolicyName).validate_python(name)
        if not 1 <= len(nodes) <= 8 or len({node.node_id for node in nodes}) != len(nodes):
            raise ValueError("Own quota requires explicit unique node usage methods")
        self.nodes = tuple(
            CurrentUsageNode.model_validate(n.model_dump(mode="json")) for n in nodes
        )
        self.usage, self.day_progress, self.period_coverage = usage, day_progress, period_coverage
        self.clock = clock or (lambda: datetime.now(UTC))
        self.enforcement_runtime = enforcement_runtime
        if enforcement_runtime is not None and (
            enforcement_runtime.namespace != namespace
            or enforcement_runtime.name != name
            or enforcement_runtime.nodes != self.nodes
        ):
            raise ValueError("Own quota formal runtime differs from its configured sources")

    def read_external(self, actor: ExternalCommandActor, node_id: str) -> OwnPolicyUsage:
        actor = ExternalCommandActor.model_validate(actor.model_dump(mode="json"))
        if (actor.subject.provider, actor.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ):
            raise DomainError("PERMISSION_DENIED", "Own quota workspace differs", 403)
        access = AccessService(self.sessions)
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                principal = access.resolve_external_in_transaction(db, actor.subject)
                if principal is None:
                    raise DomainError("PERMISSION_DENIED", "Own quota identity is unavailable", 403)
            context = ActorContext(actor_id=principal.user_id, request_id=actor.request_id)
            result = self.read(context, node_id)
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                current = access.resolve_external_in_transaction(db, actor.subject)
                if current is None or current.user_id != principal.user_id:
                    raise DomainError("PERMISSION_DENIED", "Own quota identity changed", 403)
                _OwnSelectedSource(
                    self.sessions,
                    self.namespace,
                    self.name,
                    node_id,
                    principal.user_id,
                    self.clock,
                    self.enforcement_runtime,
                ).authorize(db, context)
            return result
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Own policy usage is unavailable", 503
            ) from None

    def accessible_nodes(self, actor: ActorContext) -> tuple[str, ...]:
        result = []
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                for node in self.nodes:
                    try:
                        _OwnSelectedSource(
                            self.sessions,
                            self.namespace,
                            self.name,
                            node.node_id,
                            actor.actor_id,
                            self.clock,
                            self.enforcement_runtime,
                        ).authorize(db, actor)
                    except DomainError as error:
                        if error.code != "PERMISSION_DENIED":
                            raise
                    else:
                        result.append(node.node_id)
            return tuple(result)
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Own policy access is unavailable", 503
            ) from None

    def read(self, actor: ActorContext, node_id: str) -> OwnPolicyUsage:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        if node_id not in {node.node_id for node in self.nodes}:
            raise DomainError("NOT_FOUND", "Own quota is not configured for this node", 404)
        provider = _OwnSelectedSource(
            self.sessions,
            self.namespace,
            self.name,
            node_id,
            actor.actor_id,
            self.clock,
            self.enforcement_runtime,
        )
        try:
            result = CurrentPolicyUsageService(
                provider,
                self.usage,
                self.nodes,
                day_progress=self.day_progress,
                period_coverage=self.period_coverage,
                roles=AccessService(self.sessions),
                namespace=self.namespace,
                clock=self.clock,
            ).read_selected(actor, CurrentPolicyUsageScope(name=self.name, node_id=node_id))
            if result is None:
                draft = OwnPolicyUsage.model_construct(
                    owner_id=actor.actor_id,
                    node_id=node_id,
                    source_name=self.name,
                    state="not_selected",
                    assessed_at=self.clock(),
                    fingerprint="0" * 64,
                )
            else:
                # Explicitly omit publication signers, audit records, source text
                # and approval history from the member response.
                draft = OwnPolicyUsage.model_construct(
                    assessment_scope="own_formal_policy_usage"
                    if result.publication.mode == "enforced"
                    else "own_shadow_policy_usage",
                    mode=result.publication.mode,
                    owner_id=actor.actor_id,
                    node_id=node_id,
                    source_name=self.name,
                    source_version=result.publication.source.version,
                    selection_revision=result.publication.revision,
                    quota_role=result.role_context.selected_role if result.role_context else None,
                    period=result.period,
                    assessed_at=result.assessed_at,
                    limit=result.limit,
                    recorded_weighted_gpu_seconds=result.recorded_weighted_gpu_seconds,
                    day_progress=result.day_progress,
                    period_coverage=result.period_coverage,
                    recorded_balance=result.recorded_balance,
                    state=result.state,
                    reason=result.reason,
                    fingerprint="0" * 64,
                )
            return OwnPolicyUsage.model_validate(
                {
                    **draft.model_dump(mode="json"),
                    "fingerprint": approval_fingerprint(
                        "own_selected_policy_usage", draft, exclude={"fingerprint"}
                    ),
                }
            )
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Own policy usage is unavailable", 503
            ) from None
