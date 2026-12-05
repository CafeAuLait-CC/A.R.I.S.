"""Bounded directory reads use saved provider endpoints and never execute inference."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import httpx
from pydantic import SecretStr, ValidationError

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.model_catalog_schemas import (
    ModelCatalogEntry,
    ModelCatalogView,
    ProviderModelCatalog,
    ReadModelCatalog,
)
from aris.intelligence.model_schemas import ModelConnection

if TYPE_CHECKING:
    from aris.intelligence.model_service import ModelWorkspaceService

MAX_CATALOG_BYTES = 4 * 1024 * 1024


class ModelCatalogTransport:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    async def read(
        self, configuration: ModelConnection, credential: SecretStr
    ) -> ProviderModelCatalog:
        configuration = ModelConnection.model_validate(configuration.model_dump())
        if configuration.protocol == "chatgpt_responses":
            raise DomainError(
                "MODEL_OAUTH_REQUIRED", "Use the personal ChatGPT model directory", 422
            )
        token = credential.get_secret_value()
        if not token or any(char in token for char in "\r\n"):
            raise DomainError(
                "MODEL_CATALOG_AUTHENTICATION", "Check the saved provider credential", 503
            )
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        params = None
        if configuration.protocol == "anthropic_messages":
            params = {"limit": 128}
            headers["anthropic-version"] = configuration.anthropic_version
            if configuration.anthropic_version == "2023-06-01":
                headers.pop("Authorization")
                headers["x-api-key"] = token
        try:
            async with asyncio.timeout(10):
                if self._client is not None:
                    return await self._read(self._client, configuration, token, headers, params)
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                    return await self._read(client, configuration, token, headers, params)
        except (httpx.HTTPError, TimeoutError):
            raise DomainError(
                "MODEL_CATALOG_UNAVAILABLE", "Model directory is temporarily unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError, ValidationError):
            raise DomainError(
                "MODEL_CATALOG_INVALID",
                "The provider did not return a supported model directory",
                503,
            ) from None

    async def _read(
        self,
        client: httpx.AsyncClient,
        configuration: ModelConnection,
        token: str,
        headers: dict[str, str],
        params: dict[str, int] | None,
    ) -> ProviderModelCatalog:
        async with client.stream(
            "GET",
            configuration.base_url.rstrip("/") + "/models",
            headers=headers,
            params=params,
            timeout=httpx.Timeout(10, connect=5),
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                code = (
                    "MODEL_CATALOG_AUTHENTICATION"
                    if response.status_code in {401, 403}
                    else "MODEL_CATALOG_UNSUPPORTED"
                    if response.status_code in {404, 405}
                    else "MODEL_CATALOG_RATE_LIMIT"
                    if response.status_code == 429
                    else "MODEL_CATALOG_UNAVAILABLE"
                )
                raise DomainError(code, "Unable to read this provider model directory", 503)
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                if len(body) > MAX_CATALOG_BYTES:
                    raise ValueError("Provider model directory exceeds its byte budget")
        data = json.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ValueError("Provider model directory requires a data list")
        raw_models = data["data"]
        more = data.get("has_more", False)
        if type(more) is not bool:
            raise ValueError("Provider directory continuation must be explicit")
        result: list[ModelCatalogEntry] = []
        seen: set[str] = set()
        for item in raw_models[:128]:
            if not isinstance(item, dict):
                raise ValueError("Provider model directory entry is invalid")
            if item.get("lifecycle") == "retired":
                continue
            identifier = item.get("id")
            label = item.get("display_name") or identifier
            if (
                not isinstance(identifier, str)
                or not isinstance(label, str)
                or token in identifier
                or token in label
                or any(ord(char) < 32 for char in label)
            ):
                raise ValueError("Provider model name is invalid")
            entry = ModelCatalogEntry(id=identifier, label=label)
            if entry.id not in seen:
                result.append(entry)
                seen.add(entry.id)
        return ProviderModelCatalog(models=tuple(result), truncated=more or len(raw_models) > 128)


class ModelCatalogService:
    def __init__(
        self, workspace: ModelWorkspaceService, transport: ModelCatalogTransport | None = None
    ) -> None:
        self.workspace, self.transport = workspace, transport or ModelCatalogTransport()

    async def read(
        self, actor: ExternalCommandActor, request: ReadModelCatalog
    ) -> ModelCatalogView:
        snapshot = await asyncio.to_thread(self.workspace.catalog_connection, actor, request)
        value = await self.transport.read(snapshot.configuration, snapshot.credential)
        return await asyncio.to_thread(self.workspace.finish_catalog, actor, snapshot, value)
