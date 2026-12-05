"""Provider-neutral model contracts; model output never carries execution authority."""

import json
from typing import Literal
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, JsonValue, model_validator

from aris.core.contracts import Contract

Protocol = Literal[
    "chat_completions", "openai_responses", "anthropic_messages", "chatgpt_responses"
]
Outcome = Literal["completed", "tool_calls", "incomplete", "refused", "failed", "interrupted"]
MAX_TOOL_DEFINITIONS = 24


class ModelContract(Contract):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ModelConnection(ModelContract):
    protocol: Protocol
    base_url: str = Field(min_length=8, max_length=2048)
    model: str = Field(min_length=1, max_length=256, pattern=r"^[^\s\x00-\x1f]+$")
    anthropic_version: Literal["2023-06-01", "2026-10-21"] = "2026-10-21"
    timeout_seconds: int = Field(default=90, ge=1, le=180, strict=True)
    output_token_limit: int = Field(default=4096, ge=1, le=32768, strict=True)
    chat_token_parameter: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    chat_instructions_role: Literal["system", "developer"] = "system"

    @model_validator(mode="after")
    def explicit_endpoint(self) -> "ModelConnection":
        try:
            url = urlsplit(self.base_url)
            port = url.port
        except ValueError:
            raise ValueError("Invalid model endpoint") from None
        loopback = url.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or (url.scheme != "https" and not (url.scheme == "http" and loopback))
            or (port is not None and not 1 <= port <= 65535)
            or any(ord(char) < 33 for char in self.base_url)
        ):
            raise ValueError("Model endpoints require HTTPS or local loopback HTTP")
        if self.protocol == "chatgpt_responses" and self.base_url != "https://api.openai.com/v1":
            raise ValueError("ChatGPT plan usage requires the public OpenAI Responses endpoint")
        return self


class ModelTool(ModelContract):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    description: str = Field(min_length=1, max_length=1024)
    parameters: dict[str, JsonValue] = Field(repr=False)


class ModelToolCall(ModelContract):
    id: str = Field(min_length=1, max_length=256)
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    arguments: dict[str, JsonValue] = Field(repr=False)

    @model_validator(mode="after")
    def bounded_arguments(self) -> "ModelToolCall":
        if len(json.dumps(self.arguments, allow_nan=False).encode()) > 16384:
            raise ValueError("Tool arguments exceed the byte budget")
        return self


class ModelToolResult(ModelContract):
    call_id: str = Field(min_length=1, max_length=256)
    content: str = Field(max_length=131072, repr=False)


class ModelMessage(ModelContract):
    role: Literal["user", "assistant"]
    text: str = Field(default="", max_length=131072, repr=False)
    calls: tuple[ModelToolCall, ...] = Field(default=(), max_length=8, repr=False)
    results: tuple[ModelToolResult, ...] = Field(default=(), max_length=8, repr=False)
    response_output: tuple[dict[str, JsonValue], ...] = Field(default=(), max_length=64, repr=False)

    @model_validator(mode="after")
    def coherent_role(self) -> "ModelMessage":
        if (self.calls and self.role != "assistant") or (self.results and self.role != "user"):
            raise ValueError("Tool calls belong to assistants and results to users")
        if self.response_output:
            from aris.intelligence.response_history import history_projection, replayable_output

            replay = replayable_output(self.response_output)
            text, calls = history_projection(replay)
            if (
                self.role != "assistant"
                or text != self.text
                or tuple(ModelToolCall.model_validate(call) for call in calls) != self.calls
            ):
                raise ValueError("Responses history differs from validated assistant output")
        if not self.text and not self.calls and not self.results:
            raise ValueError("Model messages must contain content")
        return self


class ModelRequest(ModelContract):
    instructions: str = Field(min_length=1, max_length=16384, repr=False)
    messages: tuple[ModelMessage, ...] = Field(min_length=1, max_length=64, repr=False)
    # Definitions are separate from the executor's unchanged eight-call budget.
    tools: tuple[ModelTool, ...] = Field(default=(), max_length=MAX_TOOL_DEFINITIONS)

    @model_validator(mode="after")
    def bounded_context(self) -> "ModelRequest":
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("Model tools require unique names")
        if len(self.model_dump_json().encode()) > 1048576:
            raise ValueError("Model context exceeds the byte budget")
        pending: set[str] = set()
        seen: set[str] = set()
        for message in self.messages:
            if message.calls:
                if pending or len({call.id for call in message.calls}) != len(message.calls):
                    raise ValueError("Tool calls require distinct completed exchanges")
                for call in message.calls:
                    if call.id in seen:
                        raise ValueError("Tool call identifiers cannot be reused")
                    seen.add(call.id)
                    pending.add(call.id)
            elif message.results:
                ids = [result.call_id for result in message.results]
                if len(set(ids)) != len(ids) or set(ids) != pending:
                    raise ValueError("Tool results must exactly answer the preceding calls")
                pending.clear()
            elif pending:
                raise ValueError("Tool calls must be answered before another message")
        if pending:
            raise ValueError("Pending tool calls cannot start another inference")
        return self


class ModelUsage(ModelContract):
    input_tokens: int | None = Field(default=None, ge=0, le=10**12, strict=True)
    output_tokens: int | None = Field(default=None, ge=0, le=10**12, strict=True)
    cached_input_tokens: int | None = Field(default=None, ge=0, le=10**12, strict=True)
    cache_write_input_tokens: int | None = Field(default=None, ge=0, le=10**12, strict=True)
    reasoning_output_tokens: int | None = Field(default=None, ge=0, le=10**12, strict=True)
    reported: dict[str, JsonValue] | None = Field(default=None, repr=False)

    @property
    def complete(self) -> bool:
        return self.input_tokens is not None and self.output_tokens is not None

    @model_validator(mode="after")
    def bounded_report(self) -> "ModelUsage":
        if (
            self.reported is not None
            and len(json.dumps(self.reported, allow_nan=False).encode()) > 16384
        ):
            raise ValueError("Provider usage exceeds the byte budget")
        return self


class ModelResult(ModelContract):
    outcome: Outcome
    response_output: tuple[dict[str, JsonValue], ...] = Field(default=(), max_length=64, repr=False)
    text: str = Field(default="", max_length=262144, repr=False)
    calls: tuple[ModelToolCall, ...] = Field(default=(), max_length=8, repr=False)
    usage: ModelUsage = Field(default_factory=ModelUsage)
    provider_request_id: str | None = Field(default=None, max_length=256)
    response_id: str | None = Field(default=None, max_length=256)
    error_code: (
        Literal[
            "authentication",
            "invalid_request",
            "rate_limit",
            "provider_unavailable",
            "invalid_response",
            "timeout",
            "incomplete",
            "refused",
            "output_limit",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def terminal_result(self) -> "ModelResult":
        if self.outcome == "completed" and not self.text.strip():
            raise ValueError("Completed model answers require text")
        if (self.outcome == "tool_calls") != bool(self.calls):
            raise ValueError("Only completed tool-call outcomes may contain executable proposals")
        if self.outcome in {"completed", "tool_calls"} and self.error_code is not None:
            raise ValueError("Successful results cannot contain an error")
        if self.outcome not in {"completed", "tool_calls"} and self.error_code is None:
            raise ValueError("Unsuccessful results require an explicit error")
        return self
