"""Bounded signed direct-message and owner-bound control inputs."""

from typing import Any, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from aris.core.access.schemas import AccessContract

BOOKING_ACTIONS = frozenset({"aris.direct.book.confirm", "aris.direct.book.dismiss"})
DIRECT_ACTION = "aris.direct.control"
DIRECT_SELECT = "aris.direct.model"
DIRECT_CONTROLS = frozenset(DIRECT_ACTION + "." + value for value in ("new", "models", "purpose"))


class DirectMessage(AccessContract):
    team_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Z0-9]+$")
    event_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9]+$")
    user_id: str = Field(pattern=r"^[UW][A-Z0-9]{1,127}$")
    channel_id: str = Field(pattern=r"^D[A-Z0-9]{1,127}$")
    text: str = Field(min_length=1, max_length=8192, repr=False)
    ts: str = Field(pattern=r"^[0-9]{1,20}\.[0-9]{1,12}$")
    thread_ts: str = Field(default="", pattern=r"^(?:[0-9]{1,20}\.[0-9]{1,12})?$")


class DirectExplanation(AccessContract):
    channel_id: str = Field(pattern=r"^D[A-Z0-9]{1,127}$")
    nonce: UUID
    prompt: str = Field(min_length=1, max_length=8192, repr=False)


class DirectControl(AccessContract):
    model_config = ConfigDict(populate_by_name=True)
    binding_id: UUID = Field(alias="b")
    version: int = Field(alias="v", ge=1, strict=True)
    action: Literal["new", "models", "purpose", "model"] = Field(alias="a")
    connection_id: UUID | None = Field(alias="c", default=None)
    purpose: Literal["resources", "chat"] | None = Field(alias="p", default=None)

    @model_validator(mode="after")
    def coherent(self) -> "DirectControl":
        if (self.action == "model") != (self.connection_id is not None) or (
            self.action == "purpose"
        ) != (self.purpose is not None):
            raise ValueError("Direct control parameters differ")
        return self


def direct_message(payload: dict[str, Any]) -> bool:
    event = payload.get("event")
    return (
        payload.get("type") == "event_callback"
        and isinstance(event, dict)
        and event.get("type") == "message"
        and event.get("channel_type") == "im"
        and not event.get("bot_id")
        and not event.get("subtype")
    )


def direct_interaction(payload: dict[str, Any]) -> bool:
    return payload.get("type") == "block_actions" and any(
        isinstance(action, dict)
        and action.get("action_id") in DIRECT_CONTROLS | BOOKING_ACTIONS | {DIRECT_SELECT}
        for action in payload.get("actions", [])
    )
