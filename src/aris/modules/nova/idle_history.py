"""A policy action must never be recorded as an owner command."""

from typing import Any
from uuid import UUID

IDLE_ACTOR = "system:idle-reclaim"


def idle_release(
    body: dict[str, Any], event_type: str | None, actor: str, owner: UUID
) -> UUID | None:
    if "idle_notice_id" not in body:
        if actor == IDLE_ACTOR:
            raise ValueError("Missing idle release evidence")
        return None
    notice = UUID(str(body["idle_notice_id"]))
    if (
        event_type != "reservation.released"
        or actor not in {IDLE_ACTOR, str(owner)}
        or body.get("administrative", False) is not False
        or "command_id" in body
        or body["request_id"] != "idle-" + str(notice)
    ):
        raise ValueError("Invalid idle release evidence")
    return notice
