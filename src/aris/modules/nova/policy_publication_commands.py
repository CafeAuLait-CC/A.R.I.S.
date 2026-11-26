from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_publication_schemas import PublishPolicy
from aris.modules.nova.policy_publication_service import (
    PUBLISH_PERMISSION,
    PolicyPublicationService,
)


class PublishShadowPolicyCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="policy.publish_shadow",
        required_permission=PUBLISH_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, service: PolicyPublicationService) -> None:
        service.require_writer()
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = PublishPolicy.model_validate(parameters).model_dump(mode="json")
        bounded_json(value, 8192)
        return value

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return GLOBAL_SCOPE

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return dict(
            self.service.publish_in_transaction(
                session,
                execution,
                principal,
                PublishPolicy.model_validate(parameters),
            )
        )
