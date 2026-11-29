"""Bounded provider HTTP transport. No automatic retries or business-tool execution."""

import asyncio
import json
import logging
import re
from typing import Any

import httpx
from pydantic import SecretStr, ValidationError

from aris.intelligence.model_decode import decode_result, object_value, usage_value
from aris.intelligence.model_schemas import (
    ModelConnection,
    ModelRequest,
    ModelResult,
    ModelUsage,
    Protocol,
)
from aris.intelligence.model_wire import encode_request

_LOG = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_FRAME_BYTES = 1024 * 1024


def _invalid_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _json(value: str | bytes) -> dict[str, Any]:
    return object_value(json.loads(value, parse_constant=_invalid_constant))


def _request_id(response: httpx.Response) -> str | None:
    value = response.headers.get("x-request-id") or response.headers.get("request-id")
    return value if value and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", value) else None


def _failure(response: httpx.Response) -> ModelResult:
    code = (
        "authentication"
        if response.status_code in {401, 403}
        else "rate_limit"
        if response.status_code == 429
        else "invalid_request"
        if response.status_code in {400, 404, 422}
        else "provider_unavailable"
    )
    return ModelResult(outcome="failed", error_code=code, provider_request_id=_request_id(response))


class ModelTransport:
    """Clients are injected for tests; default transport does not read proxy environment."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    async def invoke(
        self, connection: ModelConnection, credential: SecretStr, request: ModelRequest
    ) -> ModelResult:
        connection = ModelConnection.model_validate(connection.model_dump())
        body = encode_request(connection, request)
        token = credential.get_secret_value()
        if not token or any(char in token for char in "\r\n"):
            return ModelResult(outcome="failed", error_code="authentication")
        path = {
            "chat_completions": "chat/completions",
            "anthropic_messages": "messages",
            "chatgpt_responses": "responses",
            "openai_responses": "responses",
        }[connection.protocol]
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if connection.protocol == "anthropic_messages":
            headers["anthropic-version"] = connection.anthropic_version
            if connection.anthropic_version == "2023-06-01":
                headers.pop("Authorization")
                headers["x-api-key"] = token
        timeout = httpx.Timeout(float(connection.timeout_seconds), connect=10.0)
        try:
            async with asyncio.timeout(connection.timeout_seconds):
                if self._client is not None:
                    result = await self._send(
                        self._client, connection, body, path, headers, timeout
                    )
                else:
                    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                        result = await self._send(client, connection, body, path, headers, timeout)
                names = {tool.name for tool in request.tools}
                if any(call.name not in names for call in result.calls):
                    return ModelResult(
                        outcome="failed",
                        error_code="invalid_response",
                        usage=result.usage,
                        provider_request_id=result.provider_request_id,
                        response_id=result.response_id,
                    )
                return result
        except (TimeoutError, httpx.TimeoutException):
            return ModelResult(outcome="interrupted", error_code="timeout")
        except httpx.HTTPError:
            return ModelResult(outcome="failed", error_code="provider_unavailable")
        except (ValueError, ValidationError, RecursionError, UnicodeError) as error:
            _LOG.warning("ARIS_MODEL_RESPONSE invalid provider data: %s", type(error).__name__)
            return ModelResult(outcome="failed", error_code="invalid_response")

    async def _send(
        self,
        client: httpx.AsyncClient,
        connection: ModelConnection,
        body: dict[str, Any],
        path: str,
        headers: dict[str, str],
        timeout: httpx.Timeout,
    ) -> ModelResult:
        async with client.stream(
            "POST",
            connection.base_url.rstrip("/") + "/" + path,
            json=body,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                return _failure(response)
            if connection.protocol in {"chatgpt_responses", "openai_responses"}:
                declared_type = response.headers.get("content-type", "").split(";")[0].strip()
                if declared_type and declared_type != "text/event-stream":
                    kind = response.headers.get("content-type", "").split(";")[0].strip()
                    safe_kind = kind if re.fullmatch(r"[A-Za-z0-9.+/-]{1,80}", kind) else "unknown"
                    _LOG.warning(
                        "ARIS_MODEL_RESPONSE expected SSE but received HTTP %s (%s)",
                        response.status_code,
                        safe_kind,
                    )
                    return ModelResult(outcome="failed", error_code="invalid_response")
                return await self._responses(response, connection.protocol)
            raw = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE_BYTES:
                    return ModelResult(outcome="interrupted", error_code="output_limit")
            value = _json(bytes(raw))
            usage = usage_value(connection.protocol, value.get("usage"))
            try:
                return decode_result(connection.protocol, value, _request_id(response))
            except (ValueError, ValidationError, RecursionError):
                return ModelResult(
                    outcome="failed",
                    error_code="invalid_response",
                    usage=usage,
                    provider_request_id=_request_id(response),
                )

    async def _responses(self, response: httpx.Response, protocol: Protocol) -> ModelResult:
        buffer = bytearray()
        data: list[bytes] = []
        total = 0
        usage = ModelUsage()
        events_seen: list[str] = []
        try:
            async for chunk in response.aiter_bytes(chunk_size=16384):
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    return ModelResult(
                        outcome="interrupted", error_code="output_limit", usage=usage
                    )
                buffer.extend(chunk)
                while b"\n" in buffer:
                    line, _, remaining = buffer.partition(b"\n")
                    buffer = bytearray(remaining)
                    line = line.rstrip(b"\r")
                    if not line:
                        if data:
                            event = _json(b"\n".join(data))
                            tag = event.get("type")
                            known_events = {
                                "response.created",
                                "response.in_progress",
                                "response.queued",
                                "response.output_item.added",
                                "response.output_item.done",
                                "response.content_part.added",
                                "response.content_part.done",
                                "response.output_text.delta",
                                "response.output_text.done",
                                "response.reasoning_summary_text.delta",
                                "response.reasoning_summary_text.done",
                                "response.function_call_arguments.delta",
                                "response.function_call_arguments.done",
                                "response.completed",
                                "response.incomplete",
                                "response.failed",
                                "error",
                            }
                            events_seen = [
                                *events_seen[-7:],
                                tag if isinstance(tag, str) and tag in known_events else "other",
                            ]
                            data.clear()
                            terminal, usage = self._event(
                                event, usage, _request_id(response), protocol
                            )
                            if terminal is not None:
                                return terminal
                    elif line.startswith(b"data:"):
                        data.append(bytes(line[5:].lstrip(b" ")))
                    if len(buffer) + sum(map(len, data)) > MAX_FRAME_BYTES:
                        return ModelResult(
                            outcome="interrupted", error_code="output_limit", usage=usage
                        )
                if len(buffer) > MAX_FRAME_BYTES:
                    return ModelResult(
                        outcome="interrupted", error_code="output_limit", usage=usage
                    )
        except (ValueError, ValidationError, UnicodeError, RecursionError) as error:
            _LOG.warning("ARIS_MODEL_RESPONSE invalid event stream: %s", type(error).__name__)
            return ModelResult(outcome="failed", error_code="invalid_response", usage=usage)
        # A final event without the SSE blank delimiter is not a committed terminal event.
        return ModelResult(
            outcome="interrupted",
            error_code="incomplete",
            usage=usage,
            provider_request_id=_request_id(response),
        )

    @staticmethod
    def _event(
        event: dict[str, Any], prior: ModelUsage, request_id: str | None, protocol: Protocol
    ) -> tuple[ModelResult | None, ModelUsage]:
        kind = event.get("type")
        if kind not in {"response.completed", "response.failed", "response.incomplete"}:
            if kind == "error":
                return ModelResult(
                    outcome="failed",
                    error_code="provider_unavailable",
                    usage=prior,
                    provider_request_id=request_id,
                ), prior
            return None, prior
        value = object_value(event.get("response"))
        usage = usage_value(protocol, value.get("usage"))
        if kind == "response.completed":
            try:
                return decode_result(protocol, value, request_id), usage
            except (ValueError, ValidationError, RecursionError) as error:
                output = value.get("output")
                kinds = []
                parts = []
                if isinstance(output, list):
                    for block in output[:64]:
                        if not isinstance(block, dict):
                            continue
                        tag = block.get("type")
                        kinds.append(
                            tag
                            if isinstance(tag, str)
                            and tag
                            in {
                                "message",
                                "reasoning",
                                "function_call",
                                "text",
                                "tool_use",
                                "refusal",
                                "compaction",
                            }
                            else "other"
                        )
                        if isinstance(block.get("content"), list):
                            for part in block["content"][:64]:
                                tag = part.get("type") if isinstance(part, dict) else None
                                parts.append(
                                    tag
                                    if isinstance(tag, str)
                                    and tag in {"output_text", "refusal", "text"}
                                    else "other"
                                )
                _LOG.warning(
                    "ARIS_MODEL_RESPONSE invalid terminal (%s), output_types=%s content_types=%s",
                    type(error).__name__,
                    kinds,
                    parts,
                )
                return ModelResult(
                    outcome="failed",
                    error_code="invalid_response",
                    usage=usage,
                    provider_request_id=request_id,
                ), usage
        provider_error = value.get("error")
        limited = (
            isinstance(provider_error, dict)
            and provider_error.get("code") == "subscription_sharing_usage_limit_exceeded"
        )
        return ModelResult(
            outcome="failed" if kind == "response.failed" else "incomplete",
            error_code=("rate_limit" if limited else "provider_unavailable")
            if kind == "response.failed"
            else "incomplete",
            usage=usage,
            provider_request_id=request_id,
        ), usage
