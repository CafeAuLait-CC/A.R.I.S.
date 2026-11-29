"""Bind current member sessions to bounded role reads for the portal transport."""

from pydantic import JsonValue

from aris.apps.composition.functional_reads import WorkspaceBrief, dispatch_functional_read
from aris.core.access.sessions import LoginSessionService, authentication_required
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolFact
from aris.interfaces.members.workflows import workflow_read
from aris.interfaces.members.workspace import WorkspaceReader
from aris.plugins.builtins import build_builtin_host
from aris.plugins.host import ReadWorkflowResult, WorkflowCatalog


def build_reader(runtime: FunctionalReadRuntime, login: LoginSessionService) -> WorkspaceReader:
    workflows = build_builtin_host(runtime)

    def read(
        token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> ReadToolFact | WorkspaceBrief | ReadWorkflowResult | WorkflowCatalog:
        session = login.current(token)
        actor = ExternalCommandActor(subject=session.subject, request_id=request_id)
        result = (
            workflow_read(workflows, actor, payload)
            if payload.get("intent") in {"read_workflow_catalog", "read_workflow"}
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
