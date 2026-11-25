"""Bind current member sessions to bounded role reads for the portal transport."""

from pydantic import JsonValue

from aris.apps.composition.functional_reads import WorkspaceBrief, dispatch_functional_read
from aris.core.access.sessions import LoginSessionService, authentication_required
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolFact
from aris.interfaces.members.workspace import WorkspaceReader


def build_reader(runtime: FunctionalReadRuntime, login: LoginSessionService) -> WorkspaceReader:
    def read(
        token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> ReadToolFact | WorkspaceBrief:
        session = login.current(token)
        actor = ExternalCommandActor(subject=session.subject, request_id=request_id)
        result = dispatch_functional_read(runtime, actor, payload)
        current = login.current(token)
        if (
            current.subject != session.subject
            or current.principal.user_id != session.principal.user_id
        ):
            raise authentication_required()
        return result

    return read
