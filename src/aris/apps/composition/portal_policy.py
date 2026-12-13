"""Optional member policy workspace; construction never grants or publishes."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from pydantic import JsonValue
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.quota_sources import current_period_reader
from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.access.sessions import LoginSessionService
from aris.core.commands.schemas import CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.interfaces.members.own_quota import OwnQuotaSurface
from aris.interfaces.policy.history import PolicyHistoricalUsage
from aris.interfaces.policy.portal import PortalPolicyConfig, PortalPolicySurface
from aris.modules.lyra.current_coverage_progress_service import CurrentDayCoverageService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.quota_evidence_service import HistoricalQuotaEvidenceService
from aris.modules.nova.current_policy_usage import CurrentPolicyUsageService
from aris.modules.nova.own_policy_usage import OwnPolicyUsageService
from aris.modules.nova.policy_approval_commands import (
    ApprovePolicySourceCommand,
    RevokePolicySourceApprovalCommand,
)
from aris.modules.nova.policy_approval_review_service import PolicyApprovalReviewService
from aris.modules.nova.policy_approval_revocation_service import PolicyApprovalRevocationService
from aris.modules.nova.policy_approval_service import PolicyApprovalService
from aris.modules.nova.policy_catalog_commands import RecordPolicyDraftCommand
from aris.modules.nova.policy_catalog_service import PolicyCatalogService
from aris.modules.nova.policy_enforcement_commands import ConfigurePolicyEnforcementCommand
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementRequirements
from aris.modules.nova.policy_enforcement_service import PolicyEnforcementService
from aris.modules.nova.policy_history_record_commands import RecordHistoricalPolicyReviewCommand
from aris.modules.nova.policy_history_record_service import PolicyHistoricalReviewService
from aris.modules.nova.policy_publication_commands import PublishShadowPolicyCommand
from aris.modules.nova.policy_publication_service import PolicyPublicationService
from aris.modules.nova.quota_history_service import HistoricalQuotaAssessmentService
from aris.modules.nova.quota_settings_commands import UpdateQuotaSettingsCommand
from aris.modules.nova.quota_settings_service import QuotaSettingsService

POLICY_PORTAL_COMMANDS = (
    "policy.record_draft",
    "policy.record_historical_review",
    "policy.approve_source",
    "policy.revoke_source_approval",
    "policy.publish_shadow",
)


def policy_command_names(config: PortalPolicyConfig) -> tuple[str, ...]:
    return POLICY_PORTAL_COMMANDS + (
        ("policy.configure_enforcement", "policy.update_quota_settings")
        if config.enforcement_runtime is not None
        else ()
    )


class _NamedPolicyCommand(DatabaseCommand):
    def __init__(self, command: DatabaseCommand, names: tuple[str, ...]) -> None:
        self.command, self.names, self.definition = command, names, command.definition

    def _name(self, parameters: dict[str, JsonValue]) -> None:
        match parameters:
            case {"source": {"metadata": {"name": str(name)}}}:
                pass
            case {"query": {"policy": {"name": str(name)}}}:
                pass
            case {"source": {"name": str(name)}}:
                pass
            case {"name": str(name)}:
                pass
            case _:
                raise DomainError("VALIDATION_ERROR", "Policy source name is required", 422)
        if name not in self.names:
            raise DomainError("PERMISSION_DENIED", "Policy name is outside this workspace", 403)

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        normalized = self.command.normalize(parameters)
        self._name(normalized)
        return normalized

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        self._name(parameters)
        return self.command.authorization_scope(session, parameters)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        self._name(parameters)
        return self.command.execute(session, execution, principal, parameters)


@dataclass(frozen=True)
class PortalPolicyComponents:
    surface: PortalPolicySurface
    commands: tuple[DatabaseCommand, ...]
    own_quota: OwnQuotaSurface | None = None


def build_portal_policy(
    sessions: sessionmaker[Session],
    login: LoginSessionService,
    config: PortalPolicyConfig,
    *,
    clock: Callable[[], datetime] | None = None,
) -> PortalPolicyComponents:
    if config.publication.review.namespace != login.namespace:
        raise ValueError("portal policy and session workspaces must match")
    catalog = PolicyCatalogService(sessions, clock=clock)
    evidence = HistoricalQuotaEvidenceService(sessions)
    assessments = HistoricalQuotaAssessmentService(catalog, evidence)
    requirements = config.publication.review.approval
    records = PolicyHistoricalReviewService(
        catalog, assessments, requirements.history, writing_enabled=True
    )
    approvals = PolicyApprovalService(catalog, records, requirements, writing_enabled=True)
    reviews = PolicyApprovalReviewService(approvals, config.publication.review)
    publications = PolicyPublicationService(reviews, config.publication, writing_enabled=True)
    usage = IndexedUsageHistoryService(sessions, clock=clock)
    progress = CurrentDayCoverageService(sessions, clock=clock)
    period = current_period_reader(sessions, clock=clock)
    enforcement = (
        PolicyEnforcementService(
            publications,
            PolicyEnforcementRequirements(
                review=config.publication.review, runtime=config.enforcement_runtime
            ),
            writing_enabled=True,
        )
        if config.enforcement_runtime is not None
        else None
    )
    quota_settings = (
        QuotaSettingsService(catalog, config.enforcement_runtime, clock=clock)
        if config.enforcement_runtime is not None
        else None
    )
    return PortalPolicyComponents(
        surface=PortalPolicySurface(
            login,
            config,
            PolicyHistoricalUsage(assessments, evidence, requirements.history.nodes),
            publications,
            current_usage=CurrentPolicyUsageService(
                publications,
                usage,
                config.current_usage_nodes,
                clock=clock,
                day_progress=progress,
                period_coverage=period,
                roles=AccessService(sessions),
                namespace=config.publication.review.namespace,
            )
            if config.current_usage_nodes
            else None,
            enforcement=enforcement,
            quota_settings=quota_settings,
        ),
        own_quota=OwnQuotaSurface(
            login,
            OwnPolicyUsageService(
                sessions,
                login.namespace,
                config.names[0],
                config.current_usage_nodes,
                usage,
                day_progress=progress,
                period_coverage=period,
                clock=clock,
                enforcement_runtime=config.enforcement_runtime,
            ),
        )
        if len(config.names) == 1 and config.current_usage_nodes
        else None,
        commands=tuple(
            _NamedPolicyCommand(command, config.names)
            for command in (
                RecordPolicyDraftCommand(catalog),
                RecordHistoricalPolicyReviewCommand(records),
                ApprovePolicySourceCommand(approvals),
                RevokePolicySourceApprovalCommand(PolicyApprovalRevocationService(approvals)),
                PublishShadowPolicyCommand(publications),
                *(
                    (ConfigurePolicyEnforcementCommand(enforcement),)
                    if enforcement is not None
                    else ()
                ),
                *((UpdateQuotaSettingsCommand(quota_settings),) if quota_settings else ()),
            )
        ),
    )
