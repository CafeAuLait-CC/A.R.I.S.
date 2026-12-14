"""Strict alternate workspace representation for explicitly selected read workflows."""

from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.plugins.booking_handoffs import WorkflowBookingHandoffs
from aris.plugins.host import ReadWorkflowHost, ReadWorkflowResult, RunReadWorkflow, WorkflowCatalog
from aris.plugins.registry_schemas import (
    ReadWorkflowHistory,
    ReadWorkflowManagement,
    WorkflowHistoryQuery,
)
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.reminder_handoffs import WorkflowReminderHandoffs
from aris.plugins.subscription_schemas import (
    SubscriptionDraft,
    SubscriptionPage,
    SubscriptionPreview,
    SubscriptionQuery,
    SubscriptionRescheduleDraft,
    SubscriptionReschedulePreview,
    SubscriptionResultsPage,
    SubscriptionResultsQuery,
)
from aris.plugins.subscription_service import ReadSubscriptionService
from aris.plugins.trial import TrialReadWorkflow, WorkflowTrialResult
from aris.plugins.validation import CheckReadWorkflow, WorkflowCheckResult


class ReadWorkflowCatalog(AccessContract):
    intent: Literal["read_workflow_catalog"]


class ReadWorkflow(AccessContract):
    intent: Literal["read_workflow"]
    request: RunReadWorkflow


class ReadRegistry(AccessContract):
    intent: Literal["read_workflow_management"]


class ReadRegistryHistory(AccessContract):
    intent: Literal["read_workflow_history"]
    request: WorkflowHistoryQuery


class CheckRegistryDeclaration(AccessContract):
    intent: Literal["read_workflow_validation"]
    request: CheckReadWorkflow


class TrialRegistryDeclaration(AccessContract):
    intent: Literal["read_workflow_trial"]
    request: TrialReadWorkflow


class ReadSubscriptions(AccessContract):
    intent: Literal["read_workflow_subscriptions"]
    request: SubscriptionQuery = Field(default_factory=SubscriptionQuery)


class PreviewSubscription(AccessContract):
    intent: Literal["preview_read_subscription"]
    request: SubscriptionDraft


class ReadSubscriptionResults(AccessContract):
    intent: Literal["read_workflow_subscription_results"]
    request: SubscriptionResultsQuery


class PreviewSubscriptionReschedule(AccessContract):
    intent: Literal["preview_reschedule_read_subscription"]
    request: SubscriptionRescheduleDraft


_INPUT: TypeAdapter[
    Annotated[
        ReadWorkflowCatalog
        | ReadWorkflow
        | ReadRegistry
        | ReadRegistryHistory
        | CheckRegistryDeclaration
        | TrialRegistryDeclaration
        | ReadSubscriptions
        | ReadSubscriptionResults
        | PreviewSubscription
        | PreviewSubscriptionReschedule,
        Field(discriminator="intent"),
    ]
] = TypeAdapter(
    Annotated[
        ReadWorkflowCatalog
        | ReadWorkflow
        | ReadRegistry
        | ReadRegistryHistory
        | CheckRegistryDeclaration
        | TrialRegistryDeclaration
        | ReadSubscriptions
        | ReadSubscriptionResults
        | PreviewSubscription
        | PreviewSubscriptionReschedule,
        Field(discriminator="intent"),
    ]
)


def workflow_read(
    host: ReadWorkflowHost,
    actor: ExternalCommandActor,
    payload: dict[str, JsonValue],
    *,
    registry: ReadWorkflowRegistry | None = None,
    handoffs: WorkflowReminderHandoffs | None = None,
    booking_handoffs: WorkflowBookingHandoffs | None = None,
    subscriptions: ReadSubscriptionService | None = None,
) -> (
    WorkflowCatalog
    | ReadWorkflowResult
    | ReadWorkflowManagement
    | ReadWorkflowHistory
    | WorkflowCheckResult
    | WorkflowTrialResult
    | SubscriptionPage
    | SubscriptionPreview
    | SubscriptionReschedulePreview
    | SubscriptionResultsPage
):
    try:
        query = _INPUT.validate_python(payload)
    except ValidationError:
        raise DomainError(
            "PLUGIN_INPUT_INVALID", "Check the selected workflow and parameters", 422
        ) from None
    if isinstance(
        query,
        ReadSubscriptions
        | ReadSubscriptionResults
        | PreviewSubscription
        | PreviewSubscriptionReschedule,
    ):
        if subscriptions is None:
            raise DomainError("SUBSCRIPTION_UNAVAILABLE", "Scheduled queries are unavailable", 503)
        if isinstance(query, PreviewSubscriptionReschedule):
            return subscriptions.preview_reschedule(actor, query.request)
        if isinstance(query, ReadSubscriptionResults):
            return subscriptions.read_results(actor, query.request)
        return (
            subscriptions.read(actor, query.request)
            if isinstance(query, ReadSubscriptions)
            else subscriptions.preview(actor, query.request)
        )
    if isinstance(
        query,
        ReadRegistry | ReadRegistryHistory | CheckRegistryDeclaration | TrialRegistryDeclaration,
    ):
        if registry is None:
            raise DomainError("PLUGIN_UNAVAILABLE", "Workflow management is unavailable", 503)
        if isinstance(query, CheckRegistryDeclaration):
            return registry.check_declaration(actor, query.request)
        if isinstance(query, TrialRegistryDeclaration):
            return registry.trial_declaration(actor, query.request, host.runtime)
        return (
            registry.management(actor)
            if isinstance(query, ReadRegistry)
            else registry.history(actor, query.request)
        )
    builtins = host.catalog()

    def attach(request: RunReadWorkflow, result: ReadWorkflowResult) -> ReadWorkflowResult:
        if handoffs is not None:
            result = handoffs.attach(actor, request, result)
        if booking_handoffs is not None:
            result = booking_handoffs.attach(actor, request, result)
        return result

    if isinstance(query, ReadWorkflowCatalog):
        if registry is None:
            return builtins
        return WorkflowCatalog(
            workflows=(
                *builtins.workflows,
                *(host.describe(item.manifest) for item in registry.active(actor)),
            )
        )
    if registry is None or any(
        item.manifest.plugin_id == query.request.plugin_id for item in builtins.workflows
    ):
        result = host.execute(actor, query.request)
        return attach(query.request, result)
    captured = registry.current(actor, query.request.plugin_id)
    selected = ReadWorkflowHost(host.runtime, approved_capabilities=host.approved, clock=host.clock)
    selected.install(
        captured.manifest, approved_permissions=frozenset(captured.manifest.permissions)
    )
    result = selected.execute(
        actor, query.request, current_guard=lambda: registry.guard_current(actor, captured)
    )
    return attach(query.request, result)
