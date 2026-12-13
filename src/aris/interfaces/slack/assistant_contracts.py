"""Exact assistant entry points shared by the signed ingress and local gateway."""

from typing import Any

from aris.interfaces.slack.direct_contracts import direct_interaction
from aris.interfaces.slack.direct_settings import SETTINGS_CALLBACK

FORM_CALLBACK = "aris.assistant.form"
RESULT_CALLBACK = "aris.assistant.result"
WAIT_CALLBACK = "aris.assistant.wait"
STOP_ACTION = "aris.assistant.stop"
BRIDGE_PREFIX = "/internal/slack-assistant"
CALLBACKS = frozenset({FORM_CALLBACK, RESULT_CALLBACK, WAIT_CALLBACK, SETTINGS_CALLBACK})


def assistant_command(command: str, text: str) -> bool:
    return command == "/gpu" and text.split(maxsplit=1)[:1] in (
        ["ask"],
        ["chat"],
        ["settings"],
        ["new"],
        ["stop"],
        ["explain"],
    )


def assistant_interaction(payload: dict[str, Any]) -> bool:
    view = payload.get("view")
    return direct_interaction(payload) or (
        isinstance(view, dict) and view.get("callback_id") in CALLBACKS
    )
