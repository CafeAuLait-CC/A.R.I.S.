"""Provider contract tests use in-memory HTTP transports, never real credentials or calls."""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from aris.intelligence.model_decode import usage_value
from aris.intelligence.model_schemas import (
    MAX_TOOL_DEFINITIONS,
    ModelConnection,
    ModelMessage,
    ModelRequest,
    ModelTool,
    ModelToolCall,
    ModelToolResult,
    ModelUsage,
    Protocol,
)
from aris.intelligence.model_transport import ModelTransport
from aris.intelligence.model_wire import encode_request


def connection(protocol: Protocol) -> ModelConnection:
    return ModelConnection(protocol=protocol, base_url="https://api.openai.com/v1", model="chosen")


def request() -> ModelRequest:
    return ModelRequest(
        instructions="Use only authorized facts.",
        messages=(ModelMessage(role="user", text="GPU status?"),),
        tools=(
            ModelTool(
                name="hardware",
                description="Read hardware",
                parameters={"type": "object", "properties": {}},
            ),
        ),
    )


def invoke(protocol: Protocol, response: httpx.Response, *, expected=None):
    sent = []

    async def respond(raw):
        sent.append(raw)
        if expected:
            expected(raw)
        return response

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await ModelTransport(client).invoke(
                connection(protocol), SecretStr("test-key"), request()
            )

    return asyncio.run(run()), sent


def chat(*, finish="stop", usage=None, message=None):
    return {
        "id": "completion-1",
        "choices": [
            {
                "finish_reason": finish,
                "message": message or {"role": "assistant", "content": "Available"},
            }
        ],
        "usage": usage,
    }


def response_body(*, status="completed", output=None, usage=None):
    return {
        "id": "response-1",
        "status": status,
        "output": output
        if output is not None
        else [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Available"}],
            }
        ],
        "usage": usage,
    }


def sse(value, *, kind="response.completed", delimiter=True):
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream", "x-request-id": "req-1"},
        content=(
            "event: "
            + kind
            + "\r\ndata: "
            + json.dumps({"type": kind, "response": value})
            + ("\r\n\r\n" if delimiter else "")
        ).encode(),
    )


def test_protocol_requests_preserve_tools_and_explicit_chatgpt_constraints():
    req = request()
    call = ModelToolCall(id="call-1", name="hardware", arguments={})
    req = req.model_copy(
        update={
            "messages": (
                *req.messages,
                ModelMessage(role="assistant", calls=(call,)),
                ModelMessage(
                    role="user",
                    text="Summarize",
                    results=(ModelToolResult(call_id="call-1", content="{}"),),
                ),
            )
        }
    )
    chat_body = encode_request(connection("chat_completions"), req)
    assert chat_body["messages"][0]["role"] == "system"
    assert chat_body["messages"][-1]["tool_call_id"] == "call-1"
    anthropic = encode_request(connection("anthropic_messages"), req)
    assert anthropic["messages"][-1]["content"][0]["type"] == "tool_result"
    body = encode_request(connection("chatgpt_responses"), req)
    assert body["store"] is False and body["stream"] is True
    assert "max_tokens" not in body and "max_output_tokens" not in body
    assert "previous_response_id" not in body
    assert body["tools"][0]["type"] == "namespace"
    assert body["input"][1]["namespace"] == "aris"
    # The complete saved-report catalogue and approved query adapter fit together.
    # Per-response and per-question execution budgets remain independent.
    for size in (21, MAX_TOOL_DEFINITIONS):
        definitions = tuple(
            req.tools[0].model_copy(update={"name": f"read_{i}"}) for i in range(size)
        )
        expanded = ModelRequest(
            instructions=req.instructions, messages=req.messages, tools=definitions
        )
        for protocol in (
            "chat_completions",
            "openai_responses",
            "anthropic_messages",
            "chatgpt_responses",
        ):
            encoded = encode_request(connection(protocol), expanded)
            catalog = (
                encoded["tools"][0]["tools"]
                if protocol == "chatgpt_responses"
                else encoded["tools"]
            )
            assert len(catalog) == size
    with pytest.raises(ValidationError):
        ModelRequest(
            instructions=req.instructions,
            messages=req.messages,
            tools=(
                *definitions,
                definitions[0].model_copy(update={"name": "one_too_many"}),
            ),
        )
    with pytest.raises(ValidationError):
        ModelMessage(
            role="assistant",
            calls=tuple(call.model_copy(update={"id": f"call-{i}"}) for i in range(9)),
        )


def test_usage_missing_and_bad_counts_are_unknown_and_anthropic_cache_is_added_once():
    assert not usage_value("chat_completions", None).complete
    value = usage_value(
        "anthropic_messages",
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_creation_input_tokens": 30,
            "cache_read_input_tokens": 50,
        },
    )
    assert value.input_tokens == 90 and value.output_tokens == 5 and value.complete
    assert value.cached_input_tokens == 50 and value.cache_write_input_tokens == 30
    assert value.reported["input_tokens"] == 10
    bad = usage_value("chat_completions", {"prompt_tokens": True, "completion_tokens": -1})
    assert bad.input_tokens is None and bad.output_tokens is None
    bad = usage_value("anthropic_messages", {"input_tokens": 10, "cache_read_input_tokens": "50"})
    assert bad.input_tokens is None
    value = usage_value(
        "chat_completions",
        {
            "prompt_tokens": 90,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 50},
        },
    )
    assert value.input_tokens == 90 and value.cached_input_tokens == 50
    for invalid in (float("inf"), float("-inf"), float("nan")):
        reported = {"prompt_tokens": 5, "completion_tokens": 2, "extra": {"value": invalid}}
        assert usage_value("chat_completions", reported).reported is None
        with pytest.raises(ValidationError):
            ModelUsage(reported=reported)
    for number in ("1e309", "-1e309", "NaN", "Infinity", "1.25e5"):
        for protocol in (
            "chat_completions",
            "openai_responses",
            "chatgpt_responses",
            "anthropic_messages",
        ):
            counts = (
                {"prompt_tokens": 5, "completion_tokens": 2}
                if protocol == "chat_completions"
                else {"input_tokens": 5, "output_tokens": 2}
            )
            report = {**counts, "extra": {"value": "NUMBER"}}
            if protocol == "chat_completions":
                body = chat(usage=report)
            elif protocol == "anthropic_messages":
                body = {
                    "content": [{"type": "text", "text": "Available"}],
                    "stop_reason": "end_turn",
                    "usage": report,
                }
            else:
                body = response_body(usage=report)
            response = (
                sse(body)
                if protocol in {"openai_responses", "chatgpt_responses"}
                else httpx.Response(200, content=json.dumps(body))
            )
            response = httpx.Response(
                200,
                headers=response.headers,
                content=response.content.replace(b'"NUMBER"', number.encode()),
            )
            result, sent = invoke(protocol, response)
            assert len(sent) == 1 and not result.calls
            json.dumps(result.usage.reported or {}, allow_nan=False)
            if number == "1.25e5":
                assert result.outcome == "completed" and result.usage.complete
                assert result.usage.reported["extra"]["value"] == 125000.0
            else:
                assert result.outcome == "failed" and result.error_code == "invalid_response"
                assert result.usage.reported is None and not result.usage.complete


def test_chat_completion_truncation_keeps_usage_and_never_becomes_success():
    result, sent = invoke(
        "chat_completions",
        httpx.Response(
            200, json=chat(finish="length", usage={"prompt_tokens": 40, "completion_tokens": 20})
        ),
    )
    assert len(sent) == 1 and result.outcome == "incomplete" and result.usage.complete
    assert result.usage.input_tokens == 40 and result.usage.output_tokens == 20
    assert sent[0].url.path == "/v1/chat/completions"
    assert sent[0].headers["authorization"] == "Bearer test-key"
    assert "test-key" not in repr(result)


def test_anthropic_tools_and_usage_are_decoded_from_an_explicit_terminal_reason():
    body = {
        "id": "message-1",
        "content": [{"type": "tool_use", "id": "call-1", "name": "hardware", "input": {}}],
        "stop_reason": "tool_use",
        "usage": {
            "input_tokens": 20,
            "output_tokens": 3,
            "cache_creation_input_tokens": 10,
            "cache_read_input_tokens": 40,
        },
    }
    result, sent = invoke("anthropic_messages", httpx.Response(200, json=body))
    assert result.outcome == "tool_calls" and result.calls[0].name == "hardware"
    assert result.usage.input_tokens == 70
    assert sent[0].headers["anthropic-version"] == "2026-10-21"
    body["stop_reason"] = "max_tokens"
    result, _ = invoke("anthropic_messages", httpx.Response(200, json=body))
    assert result.outcome == "incomplete" and not result.calls


def test_chatgpt_requires_terminal_event_even_after_text_and_preserves_failure_usage():
    result, sent = invoke(
        "chatgpt_responses", sse(response_body(usage={"input_tokens": 15, "output_tokens": 6}))
    )
    assert len(sent) == 1 and result.outcome == "completed" and result.text == "Available"
    assert result.usage.input_tokens == 15 and result.provider_request_id == "req-1"
    missing_type = sse(response_body(usage={"input_tokens": 15, "output_tokens": 6}))
    missing_type.headers.pop("content-type")
    result, _ = invoke("chatgpt_responses", missing_type)
    assert result.outcome == "completed" and result.usage.output_tokens == 6
    wrong_type = sse(response_body())
    wrong_type.headers["content-type"] = "text/html"
    result, _ = invoke("chatgpt_responses", wrong_type)
    assert result.outcome == "failed" and result.error_code == "invalid_response"
    result, _ = invoke(
        "chatgpt_responses",
        httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content='data: {"type":"response.output_text.delta","delta":"partial"}\n\n',
        ),
    )
    assert result.outcome == "interrupted" and result.text == "" and not result.usage.complete
    result, _ = invoke(
        "chatgpt_responses",
        sse(
            response_body(status="failed", usage={"input_tokens": 15, "output_tokens": 2}),
            kind="response.failed",
        ),
    )
    assert result.outcome == "failed" and result.usage.output_tokens == 2
    result, _ = invoke("chatgpt_responses", sse(response_body(), delimiter=False))
    assert result.outcome == "interrupted"


def test_bad_tool_proposals_are_not_exposed_and_reported_usage_survives(caplog):
    usage = {"prompt_tokens": 5, "completion_tokens": 2}
    for tool in [
        {"name": "shell", "arguments": "{}"},
        {"name": "hardware", "arguments": "not-json"},
        {"name": "hardware", "arguments": '{"value": NaN}'},
        {"name": "hardware", "arguments": '{"node_id":"node-a","node_id":"node-b"}'},
        {"name": "hardware", "arguments": '{"selected":{"id":"first","id":"second"}}'},
        {"name": "hardware", "arguments": r'{"node_id":"node-a","node\u005fid":"node-b"}'},
    ]:
        body = chat(
            finish="tool_calls",
            usage=usage,
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "call-1", "type": "function", "function": tool}],
            },
        )
        result, sent = invoke("chat_completions", httpx.Response(200, json=body))
        assert result.outcome == "failed" and not result.calls and result.usage.input_tokens == 5
        assert result.usage.output_tokens == 2 and len(sent) == 1
    for protocol in ("openai_responses", "chatgpt_responses"):
        body = response_body(
            output=[
                {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "hardware",
                    **({"namespace": "aris"} if protocol == "chatgpt_responses" else {}),
                    "arguments": '{"node_id":"node-a","node_id":"node-b"}',
                }
            ],
            usage={"input_tokens": 5, "output_tokens": 2},
        )
        result, sent = invoke(protocol, sse(body))
        assert result.outcome == "failed" and result.error_code == "invalid_response"
        assert not result.calls and result.usage.input_tokens == 5 and len(sent) == 1
        assert result.usage.output_tokens == 2
    # Duplicates in the outer JSON, an SSE frame, or Anthropic's object input
    # must not be lost before the tool decoder sees them.
    anthropic = json.dumps(
        {
            "content": [
                {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "hardware",
                    "input": {"node_id": "node-a"},
                }
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    ).replace('{"node_id": "node-a"}', '{"node_id":"node-a","node_id":"node-b"}')
    ambiguous_chat = json.dumps(chat(usage=usage)).replace(
        '"choices": [', '"choices": [], "choices": ['
    )
    raw_cases = [
        ("chat_completions", httpx.Response(200, content=ambiguous_chat)),
        ("anthropic_messages", httpx.Response(200, content=anthropic)),
    ]
    for protocol in ("openai_responses", "chatgpt_responses"):
        response = sse(response_body(usage={"input_tokens": 5, "output_tokens": 2}))
        raw_cases.append(
            (
                protocol,
                httpx.Response(
                    200,
                    headers=response.headers,
                    content=response.content.replace(
                        b'"status": "completed"',
                        b'"status": "failed", "status": "completed"',
                    ),
                ),
            )
        )
    for protocol, response in raw_cases:
        result, sent = invoke(protocol, response)
        assert result.outcome == "failed" and result.error_code == "invalid_response"
        assert not result.calls and result.usage.input_tokens is None and len(sent) == 1
        assert result.usage.output_tokens is None
    body = chat(
        finish="tool_calls",
        usage=usage,
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "hardware",
                        "arguments": '{"left":{"id":1},"right":{"id":2}}',
                    },
                }
            ],
        },
    )
    valid, _ = invoke("chat_completions", httpx.Response(200, json=body))
    assert valid.outcome == "tool_calls"
    assert valid.calls[0].arguments == {"left": {"id": 1}, "right": {"id": 2}}
    body = response_body(
        output=[
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "hardware",
                "namespace": "shell",
                "arguments": "{}",
            }
        ]
    )
    result, _ = invoke("chatgpt_responses", sse(body))
    assert result.outcome == "failed" and not result.calls
    invoke(
        "chatgpt_responses",
        sse(
            response_body(
                output=[
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "private_secret", "text": "do not log"}],
                    }
                ]
            )
        ),
    )
    assert "test-key" not in caplog.text and "arguments" not in caplog.text
    assert "private_secret" not in caplog.text and "do not log" not in caplog.text


def test_http_authentication_rate_limit_and_redirect_do_not_retry_or_leak_body():
    for status, code in [
        (401, "authentication"),
        (429, "rate_limit"),
        (503, "provider_unavailable"),
        (307, "provider_unavailable"),
    ]:
        result, sent = invoke(
            "chat_completions",
            httpx.Response(
                status,
                text="test-key and private prompt",
                headers={"location": "https://other.example/steal"},
            ),
        )
        assert len(sent) == 1 and result.outcome == "failed" and result.error_code == code
        assert "private prompt" not in result.model_dump_json() and "test-key" not in repr(result)


def test_sse_split_bytes_comments_multiple_data_lines_and_stream_close():
    closed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raw = (
                ': keepalive\r\n\r\ndata: {"type":"response.completed",\r\ndata: "response":'
                + json.dumps(response_body(), ensure_ascii=False)
                + "}\r\n\r\n"
            ).encode()
            for offset in range(0, len(raw), 7):
                yield raw[offset : offset + 7]

        async def aclose(self):
            closed.append(True)

    result, _ = invoke(
        "chatgpt_responses",
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream()),
    )
    assert result.outcome == "completed" and closed == [True]


def test_external_cancellation_propagates_and_closes_connection_without_retry():
    entered = asyncio.Event()
    closed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            closed.append(True)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=Stream()
                )
            )
        ) as client:
            task = asyncio.create_task(
                ModelTransport(client).invoke(
                    connection("chatgpt_responses"), SecretStr("test-key"), request()
                )
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    assert closed == [True]


def test_connection_and_transcript_reject_ambiguous_or_untrusted_shapes():
    for endpoint in [
        "http://remote.example/v1",
        "https://user:secret@example.com/v1",
        "https://example.com/v1?token=x",
    ]:
        with pytest.raises(ValidationError):
            ModelConnection(protocol="chat_completions", base_url=endpoint, model="chosen")
    with pytest.raises(ValidationError):
        ModelConnection(
            protocol="chatgpt_responses", base_url="https://chatgpt.com/backend-api", model="chosen"
        )
    call = ModelToolCall(id="call-1", name="hardware", arguments={})
    with pytest.raises(ValidationError):
        ModelRequest(instructions="Read", messages=(ModelMessage(role="assistant", calls=(call,)),))
    with pytest.raises(ValueError):
        ModelRequest(
            instructions="Read",
            messages=(
                ModelMessage(
                    role="user", results=(ModelToolResult(call_id="orphan", content="{}"),)
                ),
            ),
        )


def test_chatgpt_encrypted_reasoning_and_assistant_phase_survive_tool_round_trip():
    output = [
        {"type": "reasoning", "id": "rs-1", "summary": [], "encrypted_content": "opaque-reasoning"},
        {
            "type": "message",
            "id": "msg-1",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "Checking"}],
            "status": "completed",
        },
        {
            "type": "function_call",
            "id": "fc-1",
            "call_id": "call-1",
            "namespace": "aris",
            "name": "hardware",
            "arguments": "{}",
            "status": "completed",
        },
    ]
    result, _ = invoke("chatgpt_responses", sse(response_body(output=output)))
    assert result.outcome == "tool_calls"
    req = request()
    req = ModelRequest(
        instructions=req.instructions,
        tools=req.tools,
        messages=(
            *req.messages,
            ModelMessage(
                role="assistant",
                text=result.text,
                calls=result.calls,
                response_output=result.response_output,
            ),
            ModelMessage(role="user", results=(ModelToolResult(call_id="call-1", content="{}"),)),
        ),
    )
    body = encode_request(connection("chatgpt_responses"), req)
    assert body["input"][1]["encrypted_content"] == "opaque-reasoning"
    assert body["input"][2]["phase"] == "commentary"
    assert body["input"][3]["call_id"] == body["input"][4]["call_id"] == "call-1"
    with pytest.raises(ValidationError):
        ModelMessage(
            role="assistant",
            text="Different",
            calls=result.calls,
            response_output=result.response_output,
        )


def test_responses_api_keys_use_flat_tools_limits_and_replay_reasoning_without_oauth():
    req = request()
    body = encode_request(connection("openai_responses"), req)
    assert body["tools"][0]["type"] == "function" and body["tools"][0]["name"] == "hardware"
    assert body["max_output_tokens"] == 4096 and body["store"] is False
    output = [
        {"type": "reasoning", "id": "rs-api", "summary": [], "encrypted_content": "opaque"},
        {
            "type": "function_call",
            "id": "fc-api",
            "call_id": "call-api",
            "name": "hardware",
            "arguments": "{}",
        },
    ]
    result, sent = invoke("openai_responses", sse(response_body(output=output)))
    assert result.outcome == "tool_calls" and result.calls[0].name == "hardware"
    assert (
        sent[0].url.path == "/v1/responses"
        and sent[0].headers["authorization"] == "Bearer test-key"
    )
    req = ModelRequest(
        instructions=req.instructions,
        tools=req.tools,
        messages=(
            *req.messages,
            ModelMessage(
                role="assistant", calls=result.calls, response_output=result.response_output
            ),
            ModelMessage(role="user", results=(ModelToolResult(call_id="call-api", content="{}"),)),
        ),
    )
    assert (
        encode_request(connection("openai_responses"), req)["input"][1]["encrypted_content"]
        == "opaque"
    )
    rejected, _ = invoke("chatgpt_responses", sse(response_body(output=output)))
    assert rejected.outcome == "failed" and not rejected.calls
    result, _ = invoke(
        "openai_responses",
        sse(
            response_body(status="incomplete", usage={"input_tokens": 9, "output_tokens": 4}),
            kind="response.incomplete",
        ),
    )
    assert result.outcome == "incomplete" and result.usage.output_tokens == 4
