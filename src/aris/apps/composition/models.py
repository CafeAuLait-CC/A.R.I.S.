"""Explicit model runtime configuration; no provider account or secret is reused implicitly."""

from pathlib import Path

import httpx
from pydantic import field_validator

from aris.core.access.schemas import AccessContract
from aris.core.access.sessions import LoginSessionService
from aris.intelligence.chatgpt_local import ChatGPTLocal
from aris.intelligence.chatgpt_oauth import ChatGPTOAuth
from aris.intelligence.credential_vault import PrivateModelVault
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_service import ModelWorkspaceService
from aris.interfaces.members.models import ModelPortal


class ModelRuntimeConfig(AccessContract):
    private_directory: Path

    @field_validator("private_directory")
    @classmethod
    def private_path(cls, value: Path) -> Path:
        if not value.is_absolute() or ".local" not in value.parts or ".." in value.parts:
            raise ValueError("Model credentials require an absolute project .local directory")
        return value


def build_model_portal(
    config: ModelRuntimeConfig, login: LoginSessionService, tools: FunctionalReadRuntime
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
    return ModelPortal(login, service, ModelExecutor(service, tools))
