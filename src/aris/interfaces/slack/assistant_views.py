"""Bounded native Slack views; model text never becomes Slack commands or mentions."""

import json
from typing import Any
from uuid import UUID, uuid4

from aris.intelligence.model_evidence import ConversationPurpose
from aris.intelligence.model_workspace_schemas import ModelConnectionView, ModelRunView
from aris.interfaces.slack.assistant_contracts import (
    FORM_CALLBACK,
    RESULT_CALLBACK,
    STOP_ACTION,
    WAIT_CALLBACK,
)
from aris.interfaces.slack.presentation import plain


def section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": plain(text)}


def run_external_id(run_id: UUID) -> str:
    return "aris.assistant.run." + str(run_id)


def base(callback: str, metadata: dict[str, Any], external_id: str) -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": callback,
        "title": plain("Aris assistant"),
        "close": plain("Close"),
        "private_metadata": json.dumps(metadata, separators=(",", ":")),
        "external_id": external_id,
    }


def form_view(
    connections: tuple[ModelConnectionView, ...],
    purpose: ConversationPurpose,
    *,
    prompt: str = "",
    previous: ModelRunView | None = None,
) -> dict[str, Any]:
    nonce = uuid4()
    metadata: dict[str, Any] = {"nonce": str(nonce)}
    blocks = [
        section(
            "Choose a model and ask a question. "
            "Resource changes still require a separate confirmation."
        )
    ]
    if previous is None:
        options = [
            {"text": plain((item.label + " · " + item.model)[:75]), "value": str(item.id)}
            for item in connections[:100]
        ]
        blocks += [
            {
                "type": "input",
                "block_id": "connection",
                "label": plain("Model"),
                "element": {
                    "type": "static_select",
                    "action_id": "connection",
                    "options": options,
                    **({"initial_option": options[0]} if len(options) == 1 else {}),
                },
            },
            {
                "type": "input",
                "block_id": "purpose",
                "label": plain("Conversation purpose"),
                "element": {
                    "type": "static_select",
                    "action_id": "purpose",
                    "options": [
                        {"text": plain("Resource assistant"), "value": "resources"},
                        {
                            "text": plain("General conversation · no resource tools"),
                            "value": "chat",
                        },
                    ],
                    "initial_option": {
                        "text": plain(
                            "Resource assistant"
                            if purpose == "resources"
                            else "General conversation · no resource tools"
                        ),
                        "value": purpose,
                    },
                },
            },
        ]
    else:
        metadata.update(
            conversation_id=str(previous.conversation_id),
            expected_version=previous.turn_index,
            connection_id=str(previous.connection_id),
            purpose=previous.purpose,
        )
        blocks.append(section("Continue this conversation with its original model and purpose."))
    blocks.append(
        {
            "type": "input",
            "block_id": "prompt",
            "label": plain("Your question"),
            "element": {
                "type": "plain_text_input",
                "action_id": "prompt",
                "multiline": True,
                "max_length": 3000,
                **({"initial_value": prompt[:3000]} if prompt else {}),
            },
        }
    )
    return {
        **base(FORM_CALLBACK, metadata, "aris.assistant.form." + str(nonce)),
        "submit": plain("Send"),
        "blocks": blocks,
    }


def waiting_view(run: ModelRunView) -> dict[str, Any]:
    return {
        **base(WAIT_CALLBACK, {"run_id": str(run.id)}, run_external_id(run.id)),
        "submit": plain("Check result"),
        "blocks": [
            section(
                "Thinking… This view updates automatically. The question is saved in your portal."
            ),
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": plain("Stop"),
                        "action_id": STOP_ACTION,
                        "value": str(run.id),
                    }
                ],
            },
        ],
    }


def result_view(run: ModelRunView, portal_url: str, *, can_continue: bool) -> dict[str, Any]:
    if run.state in {"pending", "running"}:
        return waiting_view(run)
    answer = (
        run.answer
        if run.state == "completed"
        else {
            "cancelled": "The answer was stopped. You can ask again when ready.",
            "interrupted": "The answer was interrupted. It was not automatically sent again.",
            "failed": "This answer could not be completed. Check your connection or try again.",
        }.get(run.state, "The answer is unavailable.")
    )
    blocks = [section(answer[index : index + 2800]) for index in range(0, len(answer), 2800)]
    blocks += [
        section(
            "No reservation changes were executed. "
            "Saved sources and reservation suggestions can be reviewed in the portal."
        ),
        {
            "type": "actions",
            "elements": [{"type": "button", "text": plain("Open portal"), "url": portal_url}],
        },
    ]
    return {
        **base(RESULT_CALLBACK, {"run_id": str(run.id)}, run_external_id(run.id)),
        **({"submit": plain("Ask follow-up")} if can_continue else {}),
        "blocks": blocks,
    }
