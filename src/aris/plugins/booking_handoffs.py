"""Reviewed workflow booking suggestions enter the original reservation transaction."""

from collections.abc import Callable
from datetime import datetime, timedelta

from pydantic import JsonValue, SecretStr
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.interfaces.reservations.schemas import LabeledReservationBookingPreview
from aris.modules.nova.commands import CreateReservationCommand
from aris.modules.nova.reservation_schemas import CreateReservation
from aris.modules.nova.reservation_service import ReservationService
from aris.plugins.booking_handoff_schemas import WorkflowBookingGrant, WorkflowBookingProposal
from aris.plugins.booking_handoff_signer import WorkflowBookingSigner
from aris.plugins.handoff_schemas import WorkflowHandoffSource
from aris.plugins.host import ReadWorkflowResult, RunReadWorkflow
from aris.plugins.registry_service import ReadWorkflowRegistry


class WorkflowBookingHandoffs:
    def __init__(
        self,
        registry: ReadWorkflowRegistry,
        reservations: ReservationService,
        key: SecretStr,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if registry.sessions.kw.get("bind") is not reservations.sessions.kw.get("bind"):
            raise ValueError("Workflow booking handoffs require the same database")
        self.registry = registry
        self.original = CreateReservationCommand(reservations)
        self.signer = WorkflowBookingSigner(key)
        self.clock = clock or reservations.clock

    def attach(
        self,
        actor: ExternalCommandActor,
        request: RunReadWorkflow,
        result: ReadWorkflowResult,
    ) -> ReadWorkflowResult:
        tasks = tuple(
            t
            for t in result.tasks
            if t.state == "available"
            and t.fact is not None
            and t.fact.tool == "nova.reservations.create_preview"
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
            owner = self.registry.actor(db, actor)
            for task in tasks:
                assert task.fact is not None
                source = WorkflowHandoffSource(
                    plugin_id=request.plugin_id,
                    version=request.version,
                    fingerprint=request.fingerprint,
                    revision=revision,
                    task_id=task.task_id,
                )
                self.registry.require_handoff_manifest(
                    db, source, capability="nova.reservations.create_preview"
                )
                preview = LabeledReservationBookingPreview.model_validate(task.fact.facts)
                proposal = preview.proposal
                if (
                    proposal.operation != "create"
                    or not isinstance(proposal.parameters, CreateReservation)
                    or proposal.assessment.code != "AVAILABLE"
                    or preview.resource_label is None
                ):
                    continue
                expires = min(
                    utc(proposal.generated_at) + timedelta(minutes=5),
                    utc(proposal.parameters.start_at),
                )
                if not utc(proposal.generated_at) <= now < expires:
                    raise DomainError(
                        "PLUGIN_PROPOSAL_EXPIRED", "Prepare this booking suggestion again", 409
                    )
                grant = WorkflowBookingGrant(
                    namespace=self.registry.namespace,
                    owner_id=owner,
                    source=source,
                    node_id=preview.resource_label.node_id,
                    reservation=proposal.parameters,
                    issued_at=now,
                    expires_at=expires,
                )
                proposals.append(
                    WorkflowBookingProposal(
                        token=self.signer.seal(grant), expires_at=expires, preview=preview
                    )
                )
        return result.model_copy(update={"reservation_proposals": tuple(proposals)})

    def scope(self, db: Session, token: str) -> AccessScope:
        grant = self.signer.read(token)
        scope = self.original.authorization_scope(db, grant.reservation.model_dump(mode="json"))
        if scope != AccessScope(type="node", id=grant.node_id):
            raise DomainError("PLUGIN_CHANGED", "The booking target changed; prepare it again", 409)
        return scope

    def execute(
        self, db: Session, execution: CommandExecution, principal: UserPrincipal, token: str
    ) -> dict[str, JsonValue]:
        grant = self.signer.read(token)
        if (
            grant.namespace != self.registry.namespace
            or grant.owner_id != execution.actor_id
            or principal.user_id != execution.actor_id
        ):
            raise DomainError("PERMISSION_DENIED", "Workflow booking owner differs", 403)
        now = utc(self.clock())
        if not grant.issued_at <= now < grant.expires_at:
            raise DomainError(
                "PLUGIN_PROPOSAL_EXPIRED", "Prepare this booking suggestion again", 409
            )
        if execution.scope != AccessScope(type="node", id=grant.node_id):
            raise DomainError("PERMISSION_DENIED", "Workflow booking scope differs", 403)
        self.registry.require_handoff_manifest(
            db, grant.source, capability="nova.reservations.create_preview"
        )
        return self.original.execute(
            db, execution, principal, grant.reservation.model_dump(mode="json")
        )
