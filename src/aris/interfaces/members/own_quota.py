"""Cookie-authenticated, server-scoped personal quota overview."""

from pydantic import Field, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import LoginSessionService
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.nova.own_policy_usage import OwnPolicyUsage, OwnPolicyUsageService

OWN_QUOTA_MEDIA_TYPE = "application/vnd.aris.own-quota+json"


class OwnQuotaInput(AccessContract):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class OwnQuotaSurface:
    def __init__(self, login: LoginSessionService, service: OwnPolicyUsageService) -> None:
        if login.namespace != service.namespace:
            raise ValueError("Own quota and login workspaces must match")
        self.login, self.service = login, service

    def nodes(self, actor: ActorContext) -> tuple[str, ...]:
        return self.service.accessible_nodes(actor)

    def read(self, token: str, request_id: str, payload: object) -> OwnPolicyUsage:
        try:
            query = OwnQuotaInput.model_validate(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Choose a configured quota node", 422) from None
        current = self.login.current(token)
        actor = ActorContext(actor_id=current.principal.user_id, request_id=request_id)
        result = self.service.read(actor, query.node_id)
        after = self.login.current(token)
        if after.subject != current.subject or after.principal.user_id != actor.actor_id:
            raise DomainError("PERMISSION_DENIED", "The signed-in member changed", 403)
        return result
