"""Explicit model runtime configuration; no provider account or secret is reused implicitly."""

from pathlib import Path

import httpx
from pydantic import AwareDatetime, Field, field_validator, model_validator

from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import LoginSessionService
from aris.intelligence.chatgpt_local import ChatGPTLocal
from aris.intelligence.chatgpt_oauth import ChatGPTOAuth
from aris.intelligence.credential_vault import PrivateModelVault
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_service import ModelWorkspaceService
from aris.interfaces.members.models import ModelPortal
from aris.plugins.model_queries import ApprovedQueryWorkflows
from aris.plugins.registry_service import ReadWorkflowRegistry


class ModelRuntimeConfig(AccessContract):
    private_directory: Path
    slack_assistant_user_ids: tuple[str, ...] = Field(default=(), max_length=16)
    slack_direct_messages: bool = False
    slack_direct_since: AwareDatetime | None = None

    @model_validator(mode="after")
    def direct_scope(self) -> "ModelRuntimeConfig":
        if self.slack_direct_messages and not self.slack_assistant_user_ids:
            raise ValueError("Direct messages require an explicit assistant user scope")
        if self.slack_direct_messages and self.slack_direct_since is None:
            raise ValueError("Direct messages require an explicit activation time")
        return self

    @field_validator("slack_assistant_user_ids")
    @classmethod
    def explicit_slack_users(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        import re

        if len(set(value)) != len(value) or any(
            re.fullmatch(r"[UW][A-Z0-9]{1,127}", item) is None for item in value
        ):
            raise ValueError("Assistant requires distinct Slack member IDs")
        return value

    @field_validator("private_directory")
    @classmethod
    def private_path(cls, value: Path) -> Path:
        if not value.is_absolute() or ".local" not in value.parts or ".." in value.parts:
            raise ValueError("Model credentials require an absolute project .local directory")
        return value


def build_model_portal(
    config: ModelRuntimeConfig,
    login: LoginSessionService,
    tools: FunctionalReadRuntime,
    *,
    query_workflows: bool = False,
) -> ModelPortal:
    vault = PrivateModelVault(config.private_directory, create=True)
    local = ChatGPTLocal(
        ChatGPTOAuth(
            vault, httpx.Client(trust_env=False, follow_redirects=False), clock=login.clock
        )
    )
    service = ModelWorkspaceService(
        login.sessions,
        login.namespace,
        vault,
        chatgpt=local,
        clock=login.clock,
    )
    workflows = (
        ApprovedQueryWorkflows(
            ReadWorkflowRegistry(login.sessions, login.namespace, clock=login.clock), tools
        )
        if query_workflows
        else None
    )
    return ModelPortal(login, service, ModelExecutor(service, tools, workflows=workflows))
