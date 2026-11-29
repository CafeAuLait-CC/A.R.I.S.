from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_enforcement_schemas import ConfigurePolicyEnforcement
from aris.modules.nova.policy_enforcement_service import PolicyEnforcementService
from aris.modules.nova.policy_publication_service import PUBLISH_PERMISSION


class ConfigurePolicyEnforcementCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="policy.configure_enforcement",
        required_permission=PUBLISH_PERMISSION,
        requires_confirmation=True,
    )

    def __init__(self, service: PolicyEnforcementService) -> None:
        service.require_writer()
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = ConfigurePolicyEnforcement.model_validate(parameters).model_dump(mode="json")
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
        return self.service.configure_in_transaction(
            session, execution, principal, ConfigurePolicyEnforcement.model_validate(parameters)
        )
