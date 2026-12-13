from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand, bounded_json
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.quota_settings_schemas import UpdateQuotaSettings
from aris.modules.nova.quota_settings_service import QuotaSettingsService


class UpdateQuotaSettingsCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="policy.update_quota_settings",
        required_permission="policy.publish",
        requires_confirmation=True,
    )

    def __init__(self, service: QuotaSettingsService) -> None:
        self.service = service

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        value = UpdateQuotaSettings.model_validate(parameters).model_dump(mode="json")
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
        return self.service.update_in_transaction(
            session, execution, principal, UpdateQuotaSettings.model_validate(parameters)
        )
