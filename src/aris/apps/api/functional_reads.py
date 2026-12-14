"""Bind current member sessions to bounded role reads for the portal transport."""

from pydantic import JsonValue

from aris.apps.composition.functional_reads import WorkspaceBrief, dispatch_functional_read
from aris.core.access.sessions import LoginSessionService, authentication_required
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolFact
from aris.interfaces.members.workflows import workflow_read
from aris.interfaces.members.workspace import WorkspaceReader
from aris.plugins.booking_handoffs import WorkflowBookingHandoffs
from aris.plugins.builtins import build_builtin_host
from aris.plugins.host import ReadWorkflowResult, WorkflowCatalog
from aris.plugins.registry_schemas import ReadWorkflowHistory, ReadWorkflowManagement
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.reminder_handoffs import WorkflowReminderHandoffs
from aris.plugins.subscription_schemas import (
    SubscriptionPage,
    SubscriptionPreview,
    SubscriptionReschedulePreview,
    SubscriptionResultsPage,
)
from aris.plugins.subscription_service import ReadSubscriptionService
from aris.plugins.trial import WorkflowTrialResult
from aris.plugins.validation import WorkflowCheckResult


def build_reader(
    runtime: FunctionalReadRuntime,
    login: LoginSessionService,
    *,
    handoffs: WorkflowReminderHandoffs | None = None,
    booking_handoffs: WorkflowBookingHandoffs | None = None,
    subscriptions: ReadSubscriptionService | None = None,
) -> WorkspaceReader:
    workflows = build_builtin_host(
        runtime,
        include_reminders=handoffs is not None,
        include_booking=booking_handoffs is not None,
        clock=handoffs.clock
        if handoffs is not None
        else booking_handoffs.clock
        if booking_handoffs is not None
        else None,
    )
    registry = (
        handoffs.registry
        if handoffs is not None
        else booking_handoffs.registry
        if booking_handoffs is not None
        else ReadWorkflowRegistry(login.sessions, login.namespace)
    )

    def read(
        token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> (
        ReadToolFact
        | WorkspaceBrief
        | ReadWorkflowResult
        | WorkflowCatalog
        | ReadWorkflowManagement
        | ReadWorkflowHistory
        | WorkflowCheckResult
        | WorkflowTrialResult
        | SubscriptionPage
        | SubscriptionPreview
        | SubscriptionReschedulePreview
        | SubscriptionResultsPage
    ):
        session = login.current(token)
        actor = ExternalCommandActor(subject=session.subject, request_id=request_id)
        result = (
            workflow_read(
                workflows,
                actor,
                payload,
                registry=registry,
                handoffs=handoffs,
                booking_handoffs=booking_handoffs,
                subscriptions=subscriptions,
            )
            if payload.get("intent")
            in {
                "read_workflow_subscriptions",
                "read_workflow_subscription_results",
                "preview_read_subscription",
                "preview_reschedule_read_subscription",
                "read_workflow_catalog",
                "read_workflow",
                "read_workflow_management",
                "read_workflow_history",
                "read_workflow_validation",
                "read_workflow_trial",
            }
            else dispatch_functional_read(runtime, actor, payload)
        )
        current = login.current(token)
        if (
            current.subject != session.subject
            or current.principal.user_id != session.principal.user_id
        ):
            raise authentication_required()
        return result

    return read
