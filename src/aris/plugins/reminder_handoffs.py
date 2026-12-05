"""The authenticated host can hand a read suggestion to one reviewed Core command."""

from collections.abc import Callable
from datetime import datetime, timedelta

from pydantic import SecretStr
from sqlalchemy.orm import Session

from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.reminders.schemas import CreateReminder, ReminderPreview, ReminderView
from aris.modules.reminders.service import ReminderService
from aris.plugins.handoff_schemas import (
    ConfirmWorkflowReminders,
    WorkflowHandoffSource,
    WorkflowReminderBatchResult,
    WorkflowReminderGrant,
    WorkflowReminderProposal,
)
from aris.plugins.handoff_signer import WorkflowHandoffSigner
from aris.plugins.host import ReadWorkflowResult, RunReadWorkflow
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.reminder_change_handoffs import WorkflowReminderChangeHandoffs


class WorkflowReminderHandoffs:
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
            raise ValueError("Workflow reminder handoffs require the same workspace and database")
        self.registry, self.reminders = registry, reminders
        self.signer = WorkflowHandoffSigner(key)
        self.clock = clock or reminders.clock
        self.changes = WorkflowReminderChangeHandoffs(registry, reminders, key, clock=clock)

    def attach(
        self,
        actor: ExternalCommandActor,
        request: RunReadWorkflow,
        result: ReadWorkflowResult,
    ) -> ReadWorkflowResult:
        result = self.changes.attach(actor, request, result)
        tasks = tuple(
            t
            for t in result.tasks
            if t.state == "available"
            and t.fact is not None
            and t.fact.tool == "nova.reminders.create_preview"
        )
        if not tasks:
            return result
        if (result.plugin_id, result.version, result.fingerprint, result.request_id) != (
            request.plugin_id,
            request.version,
            request.fingerprint,
            actor.request_id,
        ):
            raise DomainError("PLUGIN_PROPOSAL_INVALID", "Workflow result binding differs", 503)
        builtin = next(
            (m for m in self.registry.builtins if m.plugin_id == request.plugin_id), None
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
                source = WorkflowHandoffSource(
                    plugin_id=request.plugin_id,
                    version=request.version,
                    fingerprint=request.fingerprint,
                    revision=revision,
                    task_id=task.task_id,
                )
                self.registry.require_handoff_manifest(db, source)
                preview = ReminderPreview.model_validate(task.fact.facts)
                if preview.operation != "create" or not isinstance(
                    preview.parameters, CreateReminder
                ):
                    continue
                expires = min(
                    utc(preview.generated_at) + timedelta(minutes=5),
                    preview.parameters.due_at - timedelta(minutes=1),
                )
                if not utc(preview.generated_at) <= now < expires:
                    raise DomainError(
                        "PLUGIN_PROPOSAL_EXPIRED", "Prepare this reminder suggestion again", 409
                    )
                grant = WorkflowReminderGrant(
                    namespace=self.registry.namespace,
                    owner_id=owner,
                    source=source,
                    reminder=preview.parameters,
                    issued_at=now,
                    expires_at=expires,
                )
                proposals.append(
                    WorkflowReminderProposal(
                        token=self.signer.seal(grant),
                        expires_at=expires,
                        preview=preview,
                    )
                )
        return result.model_copy(update={"proposals": tuple(proposals)})

    def execute(self, db: Session, execution: CommandExecution, token: str) -> ReminderView:
        grant = self.signer.read(token)
        self.ready(db, execution, grant)
        return self.reminders.create_in_transaction(db, execution, grant.reminder)

    def ready(self, db: Session, execution: CommandExecution, grant: WorkflowReminderGrant) -> None:
        if grant.namespace != self.registry.namespace or grant.owner_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Workflow reminder owner differs", 403)
        now = utc(self.clock())
        if not grant.issued_at <= now < grant.expires_at:
            raise DomainError(
                "PLUGIN_PROPOSAL_EXPIRED", "Prepare this reminder suggestion again", 409
            )
        self.registry.require_handoff_manifest(db, grant.source)

    def batch_grants(self, request: ConfirmWorkflowReminders) -> tuple[WorkflowReminderGrant, ...]:
        grants = tuple(self.signer.read(token) for token in request.tokens)
        sources = {
            (
                grant.namespace.provider,
                grant.namespace.namespace,
                grant.owner_id,
                grant.source.plugin_id,
                grant.source.version,
                grant.source.fingerprint,
                grant.source.revision,
                grant.issued_at,
            )
            for grant in grants
        }
        if (
            len(sources) != 1
            or len({grant.reminder.id for grant in grants}) != len(grants)
            or len({grant.source.task_id for grant in grants}) != len(grants)
            or len({(grant.reminder.text, grant.reminder.due_at) for grant in grants})
            != len(grants)
        ):
            raise DomainError(
                "PLUGIN_PROPOSAL_INVALID", "Prepare one complete set of reminder suggestions", 422
            )
        return grants

    def execute_batch(
        self, db: Session, execution: CommandExecution, request: ConfirmWorkflowReminders
    ) -> WorkflowReminderBatchResult:
        grants = self.batch_grants(request)
        for grant in grants:
            self.ready(db, execution, grant)
        return WorkflowReminderBatchResult(
            reminders=tuple(
                self.reminders.create_in_transaction(db, execution, grant.reminder)
                for grant in grants
            )
        )
