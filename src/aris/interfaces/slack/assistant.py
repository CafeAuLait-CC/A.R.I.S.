"""Signed Slack users share the original owner-scoped, durable model service."""

import asyncio
import hashlib
import json
import logging
import time
from functools import partial
from typing import Any, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field, ValidationError

from aris.core.access.schemas import AccessContract, ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.model_evidence import ConversationPurpose
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_workspace_schemas import AskModel, ModelRunView
from aris.interfaces.slack.assistant_contracts import FORM_CALLBACK, RESULT_CALLBACK, STOP_ACTION
from aris.interfaces.slack.assistant_views import (
    form_view,
    result_view,
    run_external_id,
    waiting_view,
)
from aris.interfaces.slack.client import ModalPublisher, SlackDeliveryError
from aris.interfaces.slack.direct_booking import BookingClick
from aris.interfaces.slack.direct_contracts import (
    BOOKING_ACTIONS,
    DIRECT_ACTION,
    DIRECT_SELECT,
    DirectControl,
    DirectExplanation,
    DirectMessage,
)
from aris.interfaces.slack.direct_runtime import DirectRuntime
from aris.interfaces.slack.direct_settings import (
    SETTINGS_CALLBACK,
    ChangeDirectSettings,
    DirectSettingsMetadata,
    NewDirectConversation,
    StopDirectConversation,
    settings_saved,
    settings_view,
)
from aris.interfaces.slack.schemas import Interaction, SlackReply, SlashCommand

_LOG = logging.getLogger(__name__)


class AssistantPublisher(ModalPublisher, Protocol):
    def update_external_modal(self, external_id: str, view: dict[str, Any]) -> None: ...


class FormMetadata(AccessContract):
    nonce: UUID
    conversation_id: UUID | None = None
    expected_version: int | None = Field(default=None, ge=1, le=2000, strict=True)
    connection_id: UUID | None = None
    purpose: ConversationPurpose | None = None


class ResultMetadata(AccessContract):
    run_id: UUID


class SlackAssistant:
    def __init__(
        self,
        service: ModelWorkspaceService,
        executor: ModelExecutor,
        publisher: AssistantPublisher,
        *,
        team_id: str,
        user_ids: tuple[str, ...],
        portal_url: str,
        direct: DirectRuntime | None = None,
    ) -> None:
        if (
            service is not executor.service
            or service.namespace.provider != "slack"
            or service.namespace.namespace != team_id
            or not user_ids
            or len(set(user_ids)) != len(user_ids)
        ):
            raise ValueError(
                "Slack assistant requires an explicit matching namespace and user scope"
            )
        self.service, self.executor, self.publisher = service, executor, publisher
        self.team_id, self.user_ids, self.portal_url = team_id, frozenset(user_ids), portal_url
        if direct is not None and (
            direct.service.models is not service
            or direct.executor is not executor
            or direct.service.users != self.user_ids
        ):
            raise ValueError("Direct messages must share this assistant's explicit owner scope")
        self.direct = direct

    def direct_message(self, payload: dict[str, Any]) -> SlackReply:
        if self.direct is None:
            return SlackReply({"ok": True})
        event = payload.get("event", {})
        if event.get("user") not in self.user_ids or not str(event.get("text", "")).strip():
            return SlackReply({"ok": True})
        try:
            message = DirectMessage(
                team_id=payload["team_id"],
                event_id=payload["event_id"],
                user_id=event["user"],
                channel_id=event["channel"],
                text=event["text"],
                ts=event["ts"],
                thread_ts=event.get("thread_ts", ""),
            )
            self.direct.service.receive(message)
        except DomainError as error:
            if error.status not in {401, 403, 404}:
                raise
            return SlackReply({"ok": True})
        except (ValueError, KeyError, TypeError):
            return SlackReply({"ok": True})
        return SlackReply({"ok": True}, after_ack=self.direct.wake)

    def direct_control(self, payload: dict[str, Any]) -> SlackReply:
        if self.direct is None:
            return SlackReply({"ok": True})
        try:
            actions = payload["actions"]
            if len(actions) != 1:
                raise ValueError("one control is required")
            action = actions[0]
            if action["action_id"] in BOOKING_ACTIONS:
                click = BookingClick.parse(payload)
                return SlackReply(
                    {"ok": True}, after_ack=partial(self.direct.decide_booking, click)
                )
            raw = (
                action["selected_option"]["value"]
                if action["action_id"] == DIRECT_SELECT
                else action["value"]
            )
            command = DirectControl.model_validate_json(raw)
            expected_action = (
                DIRECT_SELECT if command.action == "model" else DIRECT_ACTION + "." + command.action
            )
            if action["action_id"] != expected_action:
                raise ValueError("control type differs")
            channel = payload["container"]["channel_id"]
            thread = payload.get("message", {}).get("thread_ts", "")
            identity = json.dumps(
                [channel, thread, payload["container"]["message_ts"], action["action_ts"], raw],
                sort_keys=True,
            )
            self.direct.service.receive_control(
                payload["team"]["id"],
                payload["user"]["id"],
                channel,
                thread,
                hashlib.sha256(identity.encode()).hexdigest(),
                command,
            )
        except DomainError as error:
            if error.status not in {401, 403, 404}:
                raise
            return SlackReply({"ok": True})
        except (ValueError, KeyError, TypeError):
            raise DomainError("VALIDATION_ERROR", "Invalid direct assistant control", 422) from None
        return SlackReply({"ok": True}, after_ack=self.direct.wake)

    def actor(self, team: str, user: str, request_id: str) -> ExternalCommandActor:
        if team != self.team_id or user not in self.user_ids:
            raise DomainError(
                "PERMISSION_DENIED", "This assistant entry is not enabled for this user", 403
            )
        actor = ExternalCommandActor(
            subject=ExternalSubject(provider="slack", namespace=team, external_id=user),
            request_id=request_id,
        )
        self.service.current_owner(actor)
        return actor

    def command(self, command: SlashCommand, request_id: str, received: float) -> SlackReply:
        actor = self.actor(command.team_id, command.user_id, request_id)
        parts = command.text.split(maxsplit=1)
        if parts[:1] == ["stop"]:
            return self._stop_command(command, actor, parts)
        if parts[:1] == ["explain"]:
            return self._explain_command(command, parts)
        if parts[:1] == ["new"]:
            if (
                self.direct is None
                or command.channel_id is None
                or not command.channel_id.startswith("D")
                or len(parts) != 1
            ):
                return SlackReply(
                    {
                        "response_type": "ephemeral",
                        "text": "Use /gpu new in your direct chat with Aris.",
                    }
                )
            if command.trigger_id is None:
                return SlackReply(
                    {
                        "response_type": "ephemeral",
                        "text": "Please run /gpu new again in your direct chat with Aris.",
                    }
                )
            nonce = uuid5(
                NAMESPACE_URL,
                "/aris.direct.new/"
                + command.team_id
                + "/"
                + command.user_id
                + "/"
                + command.channel_id
                + "/"
                + hashlib.sha256(command.trigger_id.get_secret_value().encode()).hexdigest(),
            )
            try:
                self.direct.service.new_conversation(
                    command.team_id,
                    command.user_id,
                    NewDirectConversation(channel_id=command.channel_id, nonce=nonce),
                )
            except (DomainError, ValidationError) as error:
                text = (
                    "Please wait for the current reply to finish, then try /gpu new again."
                    if isinstance(error, DomainError) and error.code == "MODEL_BUSY"
                    else "Could not start a new conversation. Please try /gpu new again."
                )
                return SlackReply({"response_type": "ephemeral", "text": text})
            return SlackReply(
                {
                    "response_type": "ephemeral",
                    "text": (
                        "New conversation started. Your model and purpose are unchanged. "
                        "Previous conversations remain in Aris."
                    ),
                }
            )
        settings = parts[:1] == ["settings"]
        if settings and (
            self.direct is None
            or command.channel_id is None
            or not command.channel_id.startswith("D")
            or len(parts) != 1
        ):
            return SlackReply(
                {
                    "response_type": "ephemeral",
                    "text": "Use /gpu settings in your direct chat with Aris.",
                }
            )
        workspace = self.service.workspace(actor)
        connections = tuple(
            item for item in workspace.connections if item.enabled and (item.owned or item.shared)
        )
        if not connections:
            return SlackReply(
                {
                    "response_type": "ephemeral",
                    "text": "No available model connection. Connect one in the Aris portal. "
                    "/gpu status, mine and usage remain available.",
                }
            )
        if command.trigger_id is None:
            raise DomainError("VALIDATION_ERROR", "A Slack modal trigger is required", 422)
        trigger = command.trigger_id.get_secret_value()
        purpose: ConversationPurpose = "chat" if parts[0] == "chat" else "resources"
        if settings:
            assert self.direct is not None and command.channel_id is not None
            state = self.direct.service.settings(
                command.team_id, command.user_id, command.channel_id
            )
            view = settings_view(state, connections)
        else:
            view = form_view(connections, purpose, prompt=parts[1] if len(parts) > 1 else "")

        def open_form() -> None:
            if time.monotonic() - received >= 2.5:
                return
            try:
                self.publisher.open_modal(trigger, view)
            except SlackDeliveryError:
                _LOG.warning("slack_assistant_modal_unavailable")

        return SlackReply(
            {
                "response_type": "ephemeral",
                "text": "Opening chat settings."
                if settings
                else "Choose a model and send your question in the assistant window.",
            },
            after_ack=open_form,
        )

    def _explain_command(self, command: SlashCommand, parts: list[str]) -> SlackReply:
        if (
            self.direct is None
            or command.channel_id is None
            or not command.channel_id.startswith("D")
            or command.trigger_id is None
            or len(parts) != 2
            or not parts[1].strip()
        ):
            return SlackReply(
                {
                    "response_type": "ephemeral",
                    "text": (
                        "Use /gpu explain <question> in your direct chat with Aris. "
                        "Vega, Lyra and Nova each answer once using one shared budget."
                    ),
                }
            )
        nonce = uuid5(
            NAMESPACE_URL,
            "/aris.direct.explain/"
            + command.team_id
            + "/"
            + command.user_id
            + "/"
            + command.channel_id
            + "/"
            + hashlib.sha256(command.trigger_id.get_secret_value().encode()).hexdigest(),
        )
        try:
            request = DirectExplanation(channel_id=command.channel_id, nonce=nonce, prompt=parts[1])
        except ValidationError:
            raise DomainError(
                "VALIDATION_ERROR", "Invalid direct explanation request", 422
            ) from None
        self.direct.service.receive_explanation(command.team_id, command.user_id, request)
        return SlackReply(
            {
                "response_type": "ephemeral",
                "text": "Received: Vega → Lyra → Nova will reply here using one shared budget.",
            },
            after_ack=self.direct.wake,
        )

    def interact(
        self, interaction: Interaction, payload: dict[str, Any], request_id: str
    ) -> SlackReply:
        actor = self.actor(interaction.team.id, interaction.user.id, request_id)
        if interaction.type == "view_closed":
            return SlackReply({"ok": True})
        view = payload.get("view")
        if not isinstance(view, dict):
            raise DomainError("VALIDATION_ERROR", "Assistant view is missing", 422)
        if interaction.type == "view_submission" and view.get("callback_id") == SETTINGS_CALLBACK:
            return self._save_direct_settings(interaction, view)
        try:
            if interaction.type == "block_actions":
                actions = [
                    action for action in interaction.actions if action.action_id == STOP_ACTION
                ]
                if len(actions) != 1 or actions[0].value is None:
                    raise ValueError("unsupported action")
                identifier = UUID(actions[0].value)
                stop_metadata = ResultMetadata.model_validate_json(view.get("private_metadata", ""))
                if stop_metadata.run_id != identifier:
                    raise ValueError("action target differs")
                self.service.read_run(actor, identifier)
                return SlackReply({"ok": True}, after_ack=partial(self._stop, actor, identifier))
            if interaction.type != "view_submission":
                raise ValueError("unsupported interaction")
            if view.get("callback_id") == FORM_CALLBACK:
                metadata = FormMetadata.model_validate_json(view.get("private_metadata", ""))
                values = view["state"]["values"]
                previous = metadata.conversation_id is not None
                connection = (
                    metadata.connection_id
                    if previous
                    else UUID(values["connection"]["connection"]["selected_option"]["value"])
                )
                purpose = (
                    metadata.purpose
                    if previous
                    else values["purpose"]["purpose"]["selected_option"]["value"]
                )
                prompt = values["prompt"]["prompt"]["value"]
                if not isinstance(prompt, str) or not 1 <= len(prompt) <= 3000:
                    raise ValueError("question length differs")
                request = AskModel(
                    connection_id=connection,
                    client_request_id=metadata.nonce,
                    prompt=prompt,
                    purpose=purpose,
                    conversation_id=metadata.conversation_id,
                    expected_version=metadata.expected_version,
                )
                run, _ = self.service.submit(actor, request)
                owner = self.service.current_owner(actor)
                return SlackReply(
                    {"response_action": "update", "view": waiting_view(run)},
                    after_ack=partial(self._answer, actor, owner, run.id),
                )
            metadata_result = ResultMetadata.model_validate_json(view.get("private_metadata", ""))
            run = self.service.read_run(actor, metadata_result.run_id)
            if view.get("callback_id") == RESULT_CALLBACK:
                if run.conversation_id is None:
                    raise ValueError("conversation is missing")
                current = self.service.read_conversation(actor, run.conversation_id)
                if not current.can_continue or current.conversation.version != run.turn_index:
                    raise DomainError(
                        "MODEL_CONVERSATION_CHANGED",
                        "Continue the latest conversation in the portal",
                        409,
                    )
                return SlackReply(
                    {"response_action": "update", "view": form_view((), run.purpose, previous=run)}
                )
            return SlackReply({"response_action": "update", "view": self._result(actor, run)})
        except DomainError as error:
            if interaction.type == "view_submission" and view.get("callback_id") == FORM_CALLBACK:
                messages = {
                    "MODEL_CONNECTION_UNAVAILABLE": "Choose an available model in the portal.",
                    "CONFLICT": "Another answer is running or this form changed. Open the portal.",
                    "MODEL_CONVERSATION_CHANGED": "Open the latest conversation in the portal.",
                    "MODEL_BUDGET_EXCEEDED": "The configured model budget has been reached.",
                }
                return SlackReply(
                    {
                        "response_action": "errors",
                        "errors": {
                            "prompt": messages.get(
                                error.code,
                                "This question could not start. Check your model in the portal.",
                            )
                        },
                    }
                )
            raise
        except (ValidationError, ValueError, KeyError, TypeError):
            if interaction.type == "view_submission" and view.get("callback_id") == FORM_CALLBACK:
                return SlackReply(
                    {
                        "response_action": "errors",
                        "errors": {
                            "prompt": "Check your question and model selection, then try again."
                        },
                    }
                )
            raise DomainError("VALIDATION_ERROR", "Invalid assistant form", 422) from None

    def _save_direct_settings(self, interaction: Interaction, view: dict[str, Any]) -> SlackReply:
        try:
            if self.direct is None:
                raise ValueError("direct settings are unavailable")
            metadata = DirectSettingsMetadata.model_validate_json(view.get("private_metadata", ""))
            values = view["state"]["values"]
            selected = values.get("fresh", {}).get("fresh", {}).get("selected_options", [])
            if selected is None:
                selected = []
            if (
                not isinstance(selected, list)
                or len(selected) > 1
                or any(
                    not isinstance(item, dict) or item.get("value") != "new" for item in selected
                )
            ):
                raise ValueError("invalid conversation choice")
            request = ChangeDirectSettings(
                **metadata.model_dump(),
                connection_id=values["connection"]["connection"]["selected_option"]["value"],
                purpose=values["purpose"]["purpose"]["selected_option"]["value"],
                new_conversation=bool(selected),
            )
            self.direct.service.change_settings(interaction.team.id, interaction.user.id, request)
            return SlackReply(
                {"response_action": "update", "view": settings_saved()}, after_ack=self.direct.wake
            )
        except DomainError as error:
            text = {
                "MODEL_BUSY": "Wait for your current answer, then save again.",
                "CONFLICT": "Chat settings changed. Close this window and use /gpu settings again.",
                "MODEL_CONNECTION_UNAVAILABLE": (
                    "Choose an available model, or reconnect in the portal."
                ),
            }.get(
                error.code,
                "These settings are unavailable. Open /gpu settings in your own direct chat.",
            )
        except (ValidationError, ValueError, KeyError, TypeError, AttributeError):
            text = "Check your model and conversation purpose, then try again."
        return SlackReply({"response_action": "errors", "errors": {"connection": text}})

    def _result(self, actor: ExternalCommandActor, run: ModelRunView) -> dict[str, Any]:
        can_continue = False
        if run.conversation_id is not None:
            current = self.service.read_conversation(actor, run.conversation_id)
            can_continue = current.can_continue and current.conversation.version == run.turn_index
        return result_view(run, self.portal_url, can_continue=can_continue)

    async def _answer(self, actor: ExternalCommandActor, owner: UUID, identifier: UUID) -> None:
        await self._update(actor, identifier)
        run = await asyncio.to_thread(self.service.read_run, actor, identifier)
        if run.state in {"pending", "running"}:
            try:
                self.executor.launch(actor, owner, identifier)
                await self.executor.wait(identifier)
            except DomainError:
                pass
        await self._update(actor, identifier)

    def _stop_command(
        self, command: SlashCommand, actor: ExternalCommandActor, parts: list[str]
    ) -> SlackReply:
        if (
            self.direct is None
            or len(parts) != 1
            or command.channel_id is None
            or not command.channel_id.startswith("D")
            or command.trigger_id is None
        ):
            return SlackReply(
                {
                    "response_type": "ephemeral",
                    "text": "Use /gpu stop in your direct chat with Aris.",
                }
            )
        nonce = uuid5(
            NAMESPACE_URL,
            "/aris.direct.stop/"
            + command.team_id
            + "/"
            + command.user_id
            + "/"
            + command.channel_id
            + "/"
            + hashlib.sha256(command.trigger_id.get_secret_value().encode()).hexdigest(),
        )
        try:
            result = self.direct.service.stop_questions(
                command.team_id,
                command.user_id,
                StopDirectConversation(channel_id=command.channel_id, nonce=nonce),
            )
        except (DomainError, ValidationError):
            return SlackReply(
                {
                    "response_type": "ephemeral",
                    "text": "Could not stop the reply. Please try /gpu stop again.",
                }
            )
        text = (
            "正在停止当前回答…"
            if result.run_ids
            else "已停止等待中的问题。"
            if result.stopped_waiting
            else "当前主私聊没有待处理的回答。"
        )
        return SlackReply(
            {"response_type": "ephemeral", "text": text},
            after_ack=partial(self._stop_direct, actor, result.run_ids),
        )

    async def _stop_direct(
        self, actor: ExternalCommandActor, identifiers: tuple[UUID, ...]
    ) -> None:
        for identifier in identifiers:
            try:
                await self.executor.cancel(actor, identifier)
            except DomainError:
                _LOG.warning("Direct reply stop requires current-owner review")
        if self.direct is not None:
            await self.direct.wake()

    async def _stop(self, actor: ExternalCommandActor, identifier: UUID) -> None:
        await self.executor.cancel(actor, identifier)
        await self._update(actor, identifier)

    async def _update(self, actor: ExternalCommandActor, identifier: UUID) -> None:
        try:
            run = await asyncio.to_thread(self.service.read_run, actor, identifier)
            view = await asyncio.to_thread(self._result, actor, run)
            # A new form changes external_id, fencing out a delayed result update.
            for attempt in range(3):
                try:
                    await asyncio.to_thread(
                        self.publisher.update_external_modal, run_external_id(identifier), view
                    )
                    break
                except SlackDeliveryError as error:
                    if (
                        error.code not in {"not_found", "view_not_found", "external_id_not_found"}
                        or attempt == 2
                    ):
                        raise
                    # Only this active view registration is retried; never repeat inference.
                    await asyncio.sleep(0.1 * (attempt + 1))
        except (DomainError, SlackDeliveryError):
            _LOG.warning("slack_assistant_result_unavailable")
