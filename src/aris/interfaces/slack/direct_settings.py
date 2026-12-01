"""An explicitly opened settings window keeps controls out of ordinary answers."""

from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import Field

from aris.core.access.schemas import AccessContract
from aris.intelligence.model_workspace_schemas import ModelConnectionView
from aris.interfaces.slack.presentation import plain

SETTINGS_CALLBACK = "aris.direct.settings"


class DirectSettingsMetadata(AccessContract):
    binding_id: UUID
    expected_version: int = Field(ge=1, strict=True)
    channel_id: str = Field(pattern=r"^D[A-Z0-9]{1,127}$")
    nonce: UUID


class DirectSettingsState(AccessContract):
    binding_id: UUID
    expected_version: int = Field(ge=1, strict=True)
    channel_id: str = Field(pattern=r"^D[A-Z0-9]{1,127}$")
    connection_id: UUID | None
    purpose: Literal["resources", "chat"]


class ChangeDirectSettings(DirectSettingsMetadata):
    connection_id: UUID
    purpose: Literal["resources", "chat"]
    new_conversation: bool = Field(default=False, strict=True)


class NewDirectConversation(AccessContract):
    channel_id: str = Field(pattern=r"^D[A-Z0-9]{1,127}$")
    nonce: UUID


class StopDirectConversation(NewDirectConversation):
    pass


class DirectStopResult(AccessContract):
    run_ids: tuple[UUID, ...] = Field(default=(), max_length=32)
    stopped_waiting: int = Field(default=0, ge=0, le=32, strict=True)


def settings_view(
    state: DirectSettingsState, connections: tuple[ModelConnectionView, ...]
) -> dict[str, Any]:
    nonce = uuid4()
    metadata = DirectSettingsMetadata(
        binding_id=state.binding_id,
        expected_version=state.expected_version,
        channel_id=state.channel_id,
        nonce=nonce,
    )
    options = [
        {"text": plain((item.label + " · " + item.model)[:75]), "value": str(item.id)}
        for item in connections[:100]
    ]
    selected = next((item for item in options if item["value"] == str(state.connection_id)), None)
    purposes = [
        {"text": plain("Resource assistant"), "value": "resources"},
        {"text": plain("General conversation · no resource tools"), "value": "chat"},
    ]
    return {
        "type": "modal",
        "callback_id": SETTINGS_CALLBACK,
        "title": plain("Chat settings"),
        "close": plain("Cancel"),
        "submit": plain("Save Changes"),
        "private_metadata": metadata.model_dump_json(),
        "blocks": [
            {
                "type": "section",
                "text": plain(
                    "Settings for this direct chat. Changing the model or purpose starts a new "
                    "conversation; previous conversations stay in the portal. Threads keep their "
                    "own settings. Use /gpu new to start fresh directly. "
                    "No question is sent from this window."
                ),
            },
            {
                "type": "input",
                "block_id": "connection",
                "label": plain("Model"),
                "element": {
                    "type": "static_select",
                    "action_id": "connection",
                    "options": options,
                    **({"initial_option": selected} if selected else {}),
                },
            },
            {
                "type": "input",
                "block_id": "purpose",
                "label": plain("Conversation purpose"),
                "element": {
                    "type": "static_select",
                    "action_id": "purpose",
                    "options": purposes,
                    "initial_option": next(
                        item for item in purposes if item["value"] == state.purpose
                    ),
                },
            },
            {
                "type": "input",
                "block_id": "fresh",
                "optional": True,
                "label": plain("Conversation"),
                "element": {
                    "type": "checkboxes",
                    "action_id": "fresh",
                    "options": [{"text": plain("Start a new conversation"), "value": "new"}],
                },
            },
        ],
    }


def settings_saved() -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": SETTINGS_CALLBACK,
        "title": plain("Chat settings"),
        "close": plain("Done"),
        "blocks": [
            {"type": "section", "text": plain("Settings saved. You can keep chatting here.")}
        ],
    }
