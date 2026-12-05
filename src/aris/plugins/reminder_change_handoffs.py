"""Signed suggestions require the current owner's reviewed Core command to execute."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from pydantic import SecretStr
from sqlalchemy.orm import Session

from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.reminders.schemas import (
    CancelReminder,
    ReminderPreview,
    ReminderView,
    ReplacedReminder,
    ReplaceReminder,
)
from aris.modules.reminders.service import ReminderService
from aris.plugins.handoff_schemas import WorkflowHandoffSource
from aris.plugins.host import ReadWorkflowResult, RunReadWorkflow
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.reminder_change_schemas import (
    ReminderChangeOperation,
    WorkflowReminderChangeGrant,
    WorkflowReminderChangeProposal,
)
from aris.plugins.reminder_change_signer import WorkflowReminderChangeSigner

_CAPABILITIES = {
    "nova.reminders.cancel_preview": "cancel",
    "nova.reminders.replace_preview": "replace",
}


class WorkflowReminderChangeHandoffs:
    def __init__(
        self,
        registry: ReadWorkflowRegistry,
        reminders: ReminderService,
        key: SecretStr,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if registry.namespace != reminders.namespace or registry.sessions.kw.get(
            "bind"
        ) is not reminders.sessions.kw.get("bind"):
            raise ValueError("Reminder changes require the same workspace and database")
        self.registry, self.reminders, self.signer = (
            registry,
            reminders,
            WorkflowReminderChangeSigner(key),
        )
        self.clock = clock or reminders.clock

    @staticmethod
    def capability(
        operation: ReminderChangeOperation,
    ) -> Literal["nova.reminders.cancel_preview", "nova.reminders.replace_preview"]:
        return (
            "nova.reminders.cancel_preview"
            if operation == "cancel"
            else "nova.reminders.replace_preview"
        )

    def attach(
        self, actor: ExternalCommandActor, request: RunReadWorkflow, result: ReadWorkflowResult
    ) -> ReadWorkflowResult:
        tasks = tuple(
            task
            for task in result.tasks
            if task.state == "available"
            and task.fact is not None
            and task.fact.tool in _CAPABILITIES
        )
        if not tasks:
            return result
        if (result.plugin_id, result.version, result.fingerprint, result.request_id) != (
            request.plugin_id,
            request.version,
            request.fingerprint,
            actor.request_id,
        ):
            raise DomainError("PLUGIN_PROPOSAL_INVALID", "Workflow change binding differs", 503)
        builtin = next(
            (item for item in self.registry.builtins if item.plugin_id == request.plugin_id), None
        )
        revision = (
            0 if builtin is not None else self.registry.current(actor, request.plugin_id).revision
        )
        now = utc(self.clock())
        proposals = []
        with self.registry.sessions() as db:
            transaction_budget(db, 100, 1000, 3000)
            owner = self.reminders.actor(db, actor.subject)
            for task in tasks:
                assert task.fact is not None
                preview = ReminderPreview.model_validate(task.fact.facts)
                if (
                    task.fact.role_id != "nova"
                    or task.role_id != "nova"
                    or preview.operation != _CAPABILITIES[task.fact.tool]
                    or not isinstance(preview.parameters, CancelReminder | ReplaceReminder)
                ):
                    raise DomainError(
                        "PLUGIN_PROPOSAL_INVALID", "Reminder change facts differ", 503
                    )
                source = WorkflowHandoffSource(
                    plugin_id=request.plugin_id,
                    version=request.version,
                    fingerprint=request.fingerprint,
                    revision=revision,
                    task_id=task.task_id,
                )
                operation: ReminderChangeOperation = (
                    "cancel" if preview.operation == "cancel" else "replace"
                )
                self.registry.require_handoff_manifest(
                    db, source, capability=self.capability(operation)
                )
                expires = utc(preview.generated_at) + timedelta(minutes=5)
                if isinstance(preview.parameters, ReplaceReminder):
                    expires = min(
                        expires, preview.parameters.replacement.due_at - timedelta(minutes=1)
                    )
                if not utc(preview.generated_at) <= now < expires:
                    raise DomainError(
                        "PLUGIN_PROPOSAL_EXPIRED", "Prepare this reminder change again", 409
                    )
                grant = WorkflowReminderChangeGrant(
                    namespace=self.registry.namespace,
                    owner_id=owner,
                    source=source,
                    operation=operation,
                    parameters=preview.parameters,
                    issued_at=now,
                    expires_at=expires,
                )
                proposals.append(
                    WorkflowReminderChangeProposal(
                        command="plugin.cancel_reminder"
                        if operation == "cancel"
                        else "plugin.replace_reminder",
                        task_id=task.task_id,
                        token=self.signer.seal(grant),
                        expires_at=expires,
                        preview=preview,
                    )
                )
        return result.model_copy(update={"reminder_change_proposals": tuple(proposals)})

    def grant(self, token: str, operation: ReminderChangeOperation) -> WorkflowReminderChangeGrant:
        value = self.signer.read(token)
        if value.operation != operation:
            raise DomainError(
                "PLUGIN_PROPOSAL_INVALID", "Reminder command differs from its suggestion", 422
            )
        return value

    def execute(
        self,
        db: Session,
        execution: CommandExecution,
        token: str,
        operation: ReminderChangeOperation,
    ) -> ReminderView | ReplacedReminder:
        value = self.grant(token, operation)
        if value.namespace != self.registry.namespace or value.owner_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Workflow reminder owner differs", 403)
        if not value.issued_at <= utc(self.clock()) < value.expires_at:
            raise DomainError("PLUGIN_PROPOSAL_EXPIRED", "Prepare this reminder change again", 409)
        self.registry.require_handoff_manifest(
            db, value.source, capability=self.capability(operation)
        )
        if isinstance(value.parameters, CancelReminder):
            return self.reminders.cancel_in_transaction(
                db, execution, value.parameters, allow_replay=False
            )
        return self.reminders.replace_in_transaction(db, execution, value.parameters)
