"""Message-surface Markdown and owner-scoped conversation controls."""

from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from aris.intelligence.model_workspace_schemas import ModelConnectionView, ModelRunView
from aris.interfaces.slack.direct_contracts import DIRECT_ACTION, DIRECT_SELECT, DirectControl
from aris.interfaces.slack.direct_models import DirectConversation


def control(binding: DirectConversation, action: str, **values: Any) -> str:
    return DirectControl(
        binding_id=UUID(binding.id), version=binding.version, action=action, **values
    ).model_dump_json(exclude_none=True, by_alias=True)


def button(label: str, value: str, action: str = DIRECT_ACTION) -> dict[str, Any]:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action + "." + DirectControl.model_validate_json(value).action,
        "value": value,
    }


def reply_body(
    binding: DirectConversation,
    text: str,
    portal_url: str,
    *,
    model_label: str = "",
    choices: tuple[ModelConnectionView, ...] = (),
    run: ModelRunView | None = None,
) -> dict[str, Any]:
    origin = urlsplit(portal_url)
    if origin.scheme not in {"http", "https"} or not origin.netloc:
        raise ValueError("Assistant portal URL is invalid")
    if len(text) > 11600:
        text = text[:11600].rsplit("\n", 1)[0] or text[:11600]
        if text.count("```") % 2:
            text += "\n```"
        text += "\n\nThis answer continues in the Aris portal."
    blocks: list[dict[str, Any]] = [{"type": "markdown", "text": text}]
    if choices:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "static_select",
                        "action_id": DIRECT_SELECT,
                        "placeholder": {"type": "plain_text", "text": "Choose a model"},
                        "options": [
                            {
                                "text": {
                                    "type": "plain_text",
                                    "text": (item.label + " · " + item.model)[:75],
                                },
                                "value": control(binding, "model", connection_id=item.id),
                            }
                            for item in choices[:100]
                        ],
                    }
                ],
            }
        )
    mode = "Resource assistant" if binding.purpose == "resources" else "General conversation"
    label = (model_label + " · " if model_label else "") + mode
    blocks.append({"type": "context", "elements": [{"type": "plain_text", "text": label[:1000]}]})
    blocks.append(
        {
            "type": "actions",
            "elements": [
                button("New conversation", control(binding, "new")),
                button("Change model", control(binding, "models")),
                button(
                    "General conversation"
                    if binding.purpose == "resources"
                    else "Resource assistant",
                    control(
                        binding,
                        "purpose",
                        purpose="chat" if binding.purpose == "resources" else "resources",
                    ),
                ),
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open in Aris"},
                    "action_id": "aris.direct.portal",
                    "url": portal_url,
                },
            ],
        }
    )
    if run is not None and run.purpose == "resources":
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "plain_text",
                        "text": (
                            "Sources and reservation suggestions are available in the portal. "
                            "Reservation changes require your confirmation."
                        ),
                    }
                ],
            }
        )
    body: dict[str, Any] = {
        "channel": binding.channel_id,
        "text": text[:1800],
        "blocks": blocks,
        "mrkdwn": False,
        "parse": "none",
        "link_names": False,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    if binding.thread_ts:
        body["thread_ts"] = binding.thread_ts
    return body
