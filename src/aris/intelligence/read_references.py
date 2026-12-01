"""Explicit bounded JSON selections carry values, never capabilities or executable expressions."""

import json
from typing import Annotated, cast

from pydantic import Field, JsonValue

from aris.core.access.schemas import AccessContract
from aris.intelligence.functional import MAX_ARGUMENT_BYTES

ReferenceName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
PathPart = ReferenceName | Annotated[int, Field(strict=True, ge=0, le=49)]
RESERVED_TARGETS = frozenset(
    {
        "owner_id",
        "user_id",
        "actor",
        "actor_id",
        "subject",
        "principal",
        "namespace",
        "credential",
        "token",
        "authorization",
        "database_url",
        "slack_token",
        "api_key",
        "password",
        "secret",
        "credentials",
        "identity_namespace",
        "identity_provider",
    }
)


class ReadReference(AccessContract):
    task_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    path: tuple[PathPart, ...] = Field(min_length=1, max_length=6)


class ReferenceUnavailable(ValueError):
    pass


def select_reference(facts: dict[str, JsonValue], reference: ReadReference) -> JsonValue:
    value: JsonValue = facts
    for part in reference.path:
        if isinstance(part, str) and isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(part, int) and isinstance(value, list) and 0 <= part < len(value):
            value = value[part]
        else:
            raise ReferenceUnavailable("A required dependency value is unavailable")
    if value is None:
        raise ReferenceUnavailable("A required dependency value is unknown")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if len(encoded) > MAX_ARGUMENT_BYTES:
            raise ReferenceUnavailable("A dependency value exceeds the input budget")
        return cast(JsonValue, json.loads(encoded))
    except (ValueError, TypeError, RecursionError):
        raise ReferenceUnavailable("A dependency value is unavailable") from None
