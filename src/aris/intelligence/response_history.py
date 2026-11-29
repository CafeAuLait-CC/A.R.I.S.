"""Bounded, replayable Responses output; opaque reasoning never becomes a tool authority."""

import json
from typing import Any, cast

from pydantic import JsonValue, TypeAdapter

_OBJECT = TypeAdapter(dict[str, JsonValue])


def replayable_output(items: object) -> tuple[dict[str, JsonValue], ...]:
    if not isinstance(items, (list, tuple)) or len(items) > 64:
        raise ValueError("Invalid Responses history")
    output = []
    for raw in items:
        item = _OBJECT.validate_python(raw, strict=True)
        kind = item.get("type")
        if kind == "reasoning":
            if not isinstance(item.get("id"), str) or not item["id"]:
                raise ValueError("Reasoning history requires its identifier")
            encrypted = item.get("encrypted_content")
            if encrypted is not None and not isinstance(encrypted, str):
                raise ValueError("Invalid encrypted reasoning")
            summary = item.get("summary", [])
            if not isinstance(summary, list) or any(
                not isinstance(part, dict)
                or part.get("type") != "summary_text"
                or not isinstance(part.get("text"), str)
                for part in summary
            ):
                raise ValueError("Invalid reasoning summary")
            allowed = {"id", "type", "summary", "encrypted_content", "status"}
        elif kind == "function_call":
            if item.get("namespace") not in {None, "aris"} or any(
                not isinstance(item.get(key), str) or not item[key]
                for key in ("call_id", "name", "arguments")
            ):
                raise ValueError("Invalid function history")
            allowed = {"id", "type", "call_id", "name", "namespace", "arguments", "status"}
        elif kind == "message":
            content = item.get("content")
            if item.get("role") != "assistant" or not isinstance(content, list):
                raise ValueError("Only assistant messages can be replayed")
            cleaned: list[JsonValue] = []
            for part in content:
                if (
                    not isinstance(part, dict)
                    or part.get("type") != "output_text"
                    or not isinstance(part.get("text"), str)
                ):
                    raise ValueError("Unsupported assistant history content")
                cleaned.append({"type": "output_text", "text": part["text"], "annotations": []})
            item["content"] = cleaned
            if item.get("phase") not in {None, "commentary", "final_answer"}:
                raise ValueError("Invalid assistant phase")
            allowed = {"id", "type", "role", "content", "status", "phase"}
        else:
            raise ValueError("Unsupported Responses history item")
        output.append({key: value for key, value in item.items() if key in allowed})
    if len(json.dumps(output, allow_nan=False).encode()) > 524288:
        raise ValueError("Responses history exceeds budget")
    return tuple(output)


def history_projection(items: tuple[dict[str, JsonValue], ...]) -> tuple[str, list[dict[str, Any]]]:
    text, calls = "", []
    for item in items:
        if item["type"] == "message":
            for part in cast(list[dict[str, Any]], item["content"]):
                text += part["text"]
        elif item["type"] == "function_call":
            calls.append(
                {
                    "id": item["call_id"],
                    "name": item["name"],
                    "arguments": json.loads(str(item["arguments"])),
                }
            )
    return text, calls
