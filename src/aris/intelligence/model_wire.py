"""Explicit request shapes for the three supported provider protocols."""

import json
from typing import Any

from aris.intelligence.model_schemas import ModelConnection, ModelRequest
from aris.intelligence.response_history import replayable_output


def encode_request(connection: ModelConnection, request: ModelRequest) -> dict[str, Any]:
    request = ModelRequest.model_validate(request.model_dump())
    if connection.protocol == "chat_completions":
        return _chat(connection, request)
    if connection.protocol == "anthropic_messages":
        return _anthropic(connection, request)
    return _responses(connection, request)


def _chat(connection: ModelConnection, request: ModelRequest) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [
        {"role": connection.chat_instructions_role, "content": request.instructions}
    ]
    for message in request.messages:
        if message.text or message.calls:
            item: dict[str, Any] = {"role": message.role, "content": message.text or None}
            if message.calls:
                item["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments),
                        },
                    }
                    for call in message.calls
                ]
            messages.append(item)
        messages.extend(
            {"role": "tool", "tool_call_id": result.call_id, "content": result.content}
            for result in message.results
        )
    body: dict[str, Any] = {
        "model": connection.model,
        "messages": messages,
        "stream": False,
        connection.chat_token_parameter: connection.output_token_limit,
    }
    if request.tools:
        body["tools"] = [
            {"type": "function", "function": tool.model_dump()} for tool in request.tools
        ]
    return body


def _anthropic(connection: ModelConnection, request: ModelRequest) -> dict[str, Any]:
    messages = []
    for message in request.messages:
        # Claude requires tool results before any other content in a user turn.
        content: list[dict[str, Any]] = [
            {"type": "tool_result", "tool_use_id": result.call_id, "content": result.content}
            for result in message.results
        ]
        if message.text:
            content.append({"type": "text", "text": message.text})
        content.extend(
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            for call in message.calls
        )
        messages.append({"role": message.role, "content": content})
    body: dict[str, Any] = {
        "model": connection.model,
        "system": request.instructions,
        "messages": messages,
        "max_tokens": connection.output_token_limit,
        "stream": False,
    }
    if request.tools:
        body["tools"] = [
            {"name": tool.name, "description": tool.description, "input_schema": tool.parameters}
            for tool in request.tools
        ]
    return body


def _responses(connection: ModelConnection, request: ModelRequest) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for message in request.messages:
        if message.response_output:
            items.extend(replayable_output(message.response_output))
            continue
        if message.text:
            items.append({"role": message.role, "content": message.text})
        items.extend(
            {
                "type": "function_call",
                "call_id": call.id,
                "name": call.name,
                **({"namespace": "aris"} if connection.protocol == "chatgpt_responses" else {}),
                "arguments": json.dumps(call.arguments),
            }
            for call in message.calls
        )
        items.extend(
            {"type": "function_call_output", "call_id": result.call_id, "output": result.content}
            for result in message.results
        )
    body: dict[str, Any] = {
        "model": connection.model,
        "instructions": request.instructions,
        "input": items,
        "store": False,
        "stream": True,
    }
    if connection.protocol == "openai_responses":
        body["max_output_tokens"] = connection.output_token_limit
    if request.tools and connection.protocol == "openai_responses":
        body["tools"] = [{"type": "function", **tool.model_dump()} for tool in request.tools]
    elif request.tools:
        body["tools"] = [
            {
                "type": "namespace",
                "name": "aris",
                "description": "Authorized A.R.I.S. read-only tools",
                "tools": [{"type": "function", **tool.model_dump()} for tool in request.tools],
            }
        ]
    return body
