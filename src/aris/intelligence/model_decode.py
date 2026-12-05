"""Decode completed model proposals and reported usage without inferring missing counts."""

import json
import math
from typing import Any

from pydantic import JsonValue, TypeAdapter, ValidationError

from aris.intelligence.model_schemas import ModelResult, ModelToolCall, ModelUsage, Protocol
from aris.intelligence.response_history import replayable_output

JSON_OBJECT = TypeAdapter(dict[str, JsonValue])


def object_value(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("Expected an object")
    return value


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object field")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def decode_json_object(value: str | bytes) -> dict[str, Any]:
    """New provider data must have one unambiguous value for every object field."""
    return object_value(
        json.loads(
            value,
            object_pairs_hook=_unique_fields,
            parse_constant=_invalid_constant,
            parse_float=_finite_float,
        )
    )


def array_value(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("Expected an array")
    return value


def counter(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10**12 else None


def usage_value(protocol: Protocol, value: object) -> ModelUsage:
    if not isinstance(value, dict):
        return ModelUsage()
    try:
        report = JSON_OBJECT.validate_python(value, strict=True)
        if len(json.dumps(report, allow_nan=False).encode()) > 16384:
            return ModelUsage()
    except (ValidationError, ValueError, RecursionError):
        return ModelUsage()
    if protocol == "anthropic_messages":
        raw = counter(value.get("input_tokens"))
        cached = counter(value.get("cache_read_input_tokens", 0))
        written = counter(value.get("cache_creation_input_tokens", 0))
        total = (
            raw + cached + written
            if raw is not None and cached is not None and written is not None
            else None
        )
        details = value.get("output_tokens_details")
        return ModelUsage(
            input_tokens=total,
            output_tokens=counter(value.get("output_tokens")),
            cached_input_tokens=cached,
            cache_write_input_tokens=written,
            reasoning_output_tokens=counter(details.get("thinking_tokens"))
            if isinstance(details, dict)
            else None,
            reported=report,
        )
    chat = protocol == "chat_completions"
    details = value.get("prompt_tokens_details" if chat else "input_tokens_details")
    output_details = value.get("completion_tokens_details" if chat else "output_tokens_details")
    return ModelUsage(
        input_tokens=counter(value.get("prompt_tokens" if chat else "input_tokens")),
        output_tokens=counter(value.get("completion_tokens" if chat else "output_tokens")),
        cached_input_tokens=counter(details.get("cached_tokens"))
        if isinstance(details, dict)
        else None,
        reasoning_output_tokens=counter(output_details.get("reasoning_tokens"))
        if isinstance(output_details, dict)
        else None,
        reported=report,
    )


def _call(call_id: object, name: object, arguments: object) -> ModelToolCall:
    if isinstance(arguments, str):
        if len(arguments.encode()) > 16384:
            raise ValueError("Tool arguments exceed budget")
        arguments = JSON_OBJECT.validate_python(decode_json_object(arguments), strict=True)
    return ModelToolCall.model_validate({"id": call_id, "name": name, "arguments": arguments})


def decode_result(protocol: Protocol, value: object, request_id: str | None = None) -> ModelResult:
    body = object_value(value)
    usage = usage_value(protocol, body.get("usage"))
    calls: list[ModelToolCall] = []
    text = ""
    outcome = "completed"
    error = None
    if protocol == "chat_completions":
        choices = array_value(body.get("choices"))
        if len(choices) != 1:
            raise ValueError("Expected one model completion")
        choice = object_value(choices[0])
        message = object_value(choice.get("message"))
        if message.get("role") != "assistant":
            raise ValueError("Expected an assistant completion")
        text = message.get("content") or ""
        if not isinstance(text, str):
            raise ValueError("Expected text output")
        finish = choice.get("finish_reason")
        if finish == "tool_calls":
            for item in array_value(message.get("tool_calls")):
                tool = object_value(item)
                function = object_value(tool.get("function"))
                if tool.get("type") != "function":
                    raise ValueError("Unsupported tool type")
                calls.append(_call(tool.get("id"), function.get("name"), function.get("arguments")))
            outcome = "tool_calls"
        elif message.get("refusal") or finish == "content_filter":
            outcome, error = "refused", "refused"
        elif finish != "stop":
            outcome, error = "incomplete", "incomplete"
        elif message.get("tool_calls"):
            raise ValueError("Tool calls lack a tool-call terminal state")
    else:
        anthropic = protocol == "anthropic_messages"
        items = array_value(body.get("content" if anthropic else "output"))
        for item in items:
            block = object_value(item)
            kind = block.get("type")
            if kind == "text" and anthropic:
                text += _text(block.get("text"))
            elif kind == "tool_use" and anthropic:
                calls.append(_call(block.get("id"), block.get("name"), block.get("input")))
            elif kind == "message" and not anthropic:
                if block.get("role") != "assistant":
                    raise ValueError("Expected an assistant message")
                for raw in array_value(block.get("content")):
                    part = object_value(raw)
                    if part.get("type") == "output_text":
                        text += _text(part.get("text"))
                    elif part.get("type") == "refusal":
                        outcome, error = "refused", "refused"
            elif kind == "function_call" and not anthropic:
                if block.get("namespace") != ("aris" if protocol == "chatgpt_responses" else None):
                    raise ValueError("Unrecognized tool namespace")
                calls.append(_call(block.get("call_id"), block.get("name"), block.get("arguments")))
            elif kind not in {"thinking", "redacted_thinking", "reasoning"}:
                raise ValueError("Unsupported model output block")
        finish = body.get("stop_reason" if anthropic else "status")
        if finish not in (
            {"end_turn", "stop_sequence", "tool_use"} if anthropic else {"completed"}
        ):
            outcome, error = "incomplete", "incomplete"
            calls.clear()
        elif outcome == "refused":
            calls.clear()
        elif calls:
            if anthropic and finish != "tool_use":
                raise ValueError("Tool calls lack a tool-use terminal state")
            outcome = "tool_calls"
        elif anthropic and finish == "tool_use":
            raise ValueError("Tool-use terminal state lacks calls")
    if len({call.id for call in calls}) != len(calls):
        raise ValueError("Duplicate tool-call identifiers")
    return ModelResult.model_validate(
        {
            "response_output": (
                replayable_output(body["output"])
                if protocol in {"chatgpt_responses", "openai_responses"} and outcome == "tool_calls"
                else ()
            ),
            "outcome": outcome,
            "text": text,
            "calls": calls,
            "usage": usage,
            "provider_request_id": request_id,
            "response_id": body.get("id"),
            "error_code": error,
        }
    )


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return value
