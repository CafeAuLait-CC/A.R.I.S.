"""Durable direct replies use the same public owner-scoped model service as the portal."""

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from aris.core.access.schemas import ExternalSubject
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError, TransportReceipt
from aris.core.time import utc
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_workspace_schemas import AskModel, ModelConnectionView, ModelRunView
from aris.intelligence.role_dialogue import RoleDialogueSettings
from aris.intelligence.workspace_budget import daily_budget_error_text
from aris.interfaces.slack.direct_booking import BookingClick, DirectBookings, Review
from aris.interfaces.slack.direct_change import DirectChanges, parse_edit
from aris.interfaces.slack.direct_contracts import DirectControl, DirectExplanation, DirectMessage
from aris.interfaces.slack.direct_models import DirectConversation, DirectInput, DirectOutput
from aris.interfaces.slack.direct_order import explicit_order, split_order
from aris.interfaces.slack.direct_repo import DirectRepository
from aris.interfaces.slack.direct_settings import (
    ChangeDirectSettings,
    DirectSettingsState,
    DirectStopResult,
    NewDirectConversation,
    StopDirectConversation,
)
from aris.interfaces.slack.direct_views import reply_body
from aris.modules.nova.group_booking import DirectOrder


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class DirectWork:
    identifier: UUID
    actor: ExternalCommandActor
    owner: UUID
    request: AskModel


@dataclass(frozen=True)
class DirectDelivery:
    identifier: UUID
    channel: str
    body: dict[str, Any]
    update_ts: str | None = None


class DirectService:
    def __init__(
        self,
        models: ModelWorkspaceService,
        *,
        team: str,
        users: tuple[str, ...],
        portal_url: str,
        accept_after: datetime | None = None,
        bookings: DirectBookings | None = None,
        changes: DirectChanges | None = None,
    ) -> None:
        if (
            models.namespace.provider != "slack"
            or models.namespace.namespace != team
            or not users
            or len(set(users)) != len(users)
        ):
            raise ValueError("Direct conversations require a matching explicit owner scope")
        self.models, self.team, self.users, self.portal_url = (
            models,
            team,
            frozenset(users),
            portal_url,
        )
        self.bookings = bookings
        self.changes = changes
        self.accept_after = Decimal(
            str(utc(accept_after or datetime(1970, 1, 1, tzinfo=UTC)).timestamp())
        )

    def actor(self, user: str, request: str) -> tuple[ExternalCommandActor, UUID]:
        if user not in self.users:
            raise DomainError(
                "PERMISSION_DENIED", "Direct assistant is not enabled for this user", 403
            )
        actor = ExternalCommandActor(
            subject=ExternalSubject(provider="slack", namespace=self.team, external_id=user),
            request_id=request,
        )
        return actor, self.models.current_owner(actor)

    @contextmanager
    def transaction(self, *, timeout_ms: int = 6000) -> Iterator[DirectRepository]:
        with self.models.sessions.begin() as session:
            transaction_budget(session, 100, 1500, timeout_ms)
            yield DirectRepository(session, self.team)

    def receive(self, message: DirectMessage) -> bool:
        if message.team_id != self.team:
            raise DomainError("PERMISSION_DENIED", "Workspace differs", 403)
        if Decimal(message.ts) < self.accept_after:
            return False
        _, owner = self.actor(message.user_id, "dm-receive-" + digest(message.event_id))
        body = encode({"text": message.text, "ts": message.ts})
        fp = digest(encode(message.model_dump(mode="json")))
        with self.transaction() as repo:
            repo.add(
                DirectConversation,
                {
                    "id": str(uuid4()),
                    "team_id": self.team,
                    "user_id": message.user_id,
                    "owner_id": str(owner),
                    "channel_id": message.channel_id,
                    "thread_ts": message.thread_ts,
                    "connection_id": None,
                    "conversation_id": None,
                    "purpose": "resources",
                    "version": 1,
                    "created_at": self.models.clock(),
                },
            )
            binding = repo.scope(message.user_id, message.channel_id, message.thread_ts)
            assert binding is not None
            if binding.owner_id != str(owner):
                raise DomainError("PERMISSION_DENIED", "Direct conversation identity changed", 403)
            return self._receive(repo, binding, "e:" + message.event_id, fp, body)

    def receive_control(
        self, team: str, user: str, channel: str, thread: str, external: str, control: DirectControl
    ) -> bool:
        if team != self.team:
            raise DomainError("PERMISSION_DENIED", "Workspace differs", 403)
        _, owner = self.actor(user, "dm-control-" + external[:64])
        body = encode({"control": control.model_dump(mode="json", exclude_none=True)})
        with self.transaction() as repo:
            binding = repo.binding(str(control.binding_id))
            if binding is None or (
                binding.user_id,
                binding.owner_id,
                binding.channel_id,
                binding.thread_ts,
            ) != (user, str(owner), channel, thread):
                raise DomainError("NOT_FOUND", "Direct conversation was not found", 404)
            return self._receive(repo, binding, "i:" + external, digest(body), body)

    def receive_explanation(self, team: str, user: str, request: DirectExplanation) -> bool:
        request = DirectExplanation.model_validate(request.model_dump())
        if team != self.team:
            raise DomainError("PERMISSION_DENIED", "Workspace differs", 403)
        if not request.prompt.strip():
            raise DomainError("VALIDATION_ERROR", "Invalid direct explanation request", 422)
        _, owner = self.actor(user, "dm-explanation-" + str(request.nonce))
        body = encode({"text": request.prompt, "role_explanation": True})
        with self.transaction() as repo:
            binding = self._main_binding(repo, user, owner, request.channel_id)
            return self._receive(repo, binding, "r:" + str(request.nonce), digest(body), body)

    def settings(self, team: str, user: str, channel: str) -> DirectSettingsState:
        # Slash settings deliberately address the main direct chat, never another thread.
        if team != self.team or not channel.startswith("D"):
            raise DomainError("PERMISSION_DENIED", "Open settings in your direct chat", 403)
        _, owner = self.actor(user, "dm-settings")
        with self.transaction() as repo:
            binding = self._main_binding(repo, user, owner, channel)
            return DirectSettingsState(
                binding_id=binding.id,
                expected_version=binding.version,
                channel_id=binding.channel_id,
                connection_id=binding.connection_id,
                purpose=binding.purpose,
            )

    def _main_binding(
        self, repo: DirectRepository, user: str, owner: UUID, channel: str
    ) -> DirectConversation:
        repo.add(
            DirectConversation,
            {
                "id": str(uuid4()),
                "team_id": self.team,
                "user_id": user,
                "owner_id": str(owner),
                "channel_id": channel,
                "thread_ts": "",
                "connection_id": None,
                "conversation_id": None,
                "purpose": "resources",
                "version": 1,
                "created_at": self.models.clock(),
            },
        )
        binding = repo.scope(user, channel, "")
        assert binding is not None
        if binding.owner_id != str(owner):
            raise DomainError("PERMISSION_DENIED", "Direct conversation identity changed", 403)
        return binding

    def change_settings(self, team: str, user: str, request: ChangeDirectSettings) -> None:
        request = ChangeDirectSettings.model_validate(request.model_dump())
        if team != self.team:
            raise DomainError("PERMISSION_DENIED", "Workspace differs", 403)
        actor, owner = self.actor(user, "dm-settings-" + str(request.nonce))
        workspace = self.models.workspace(actor)
        body = encode({"settings": request.model_dump(mode="json")})
        external = "s:" + str(request.nonce)
        with self.transaction() as repo:
            binding = repo.binding(str(request.binding_id))
            if binding is None or (
                binding.user_id,
                binding.owner_id,
                binding.channel_id,
                binding.thread_ts,
            ) != (user, str(owner), request.channel_id, ""):
                raise DomainError("NOT_FOUND", "Direct conversation was not found", 404)
            old = repo.received(external)
            if old is not None:
                if old.binding_id != binding.id or old.fingerprint != digest(body):
                    raise DomainError("CONFLICT", "Settings request identity differs", 409)
                return
            if binding.version != request.expected_version:
                raise DomainError("CONFLICT", "Chat settings changed; open them again", 409)
            if workspace.active_run is not None or repo.working(binding.id):
                raise DomainError("MODEL_BUSY", "Wait for the current answer, then save again", 409)
            if not any(
                item.id == request.connection_id and item.enabled and (item.owned or item.shared)
                for item in workspace.connections
            ):
                raise DomainError("MODEL_CONNECTION_UNAVAILABLE", "Choose an available model", 409)
            if request.new_conversation or (binding.connection_id, binding.purpose) != (
                str(request.connection_id),
                request.purpose,
            ):
                binding.connection_id = str(request.connection_id)
                binding.purpose = request.purpose
                binding.conversation_id = None
                binding.version += 1
            if not repo.add(
                DirectInput,
                {
                    "id": str(uuid4()),
                    "binding_id": binding.id,
                    "team_id": self.team,
                    "external_id": external,
                    "fingerprint": digest(body),
                    "payload": body,
                    "model_request": "",
                    "state": "finished",
                    "created_at": self.models.clock(),
                },
            ):
                raise DomainError("CONFLICT", "Settings request identity differs", 409)

    def stop_questions(
        self, team: str, user: str, request: StopDirectConversation
    ) -> DirectStopResult:
        request = StopDirectConversation.model_validate(request.model_dump())
        if team != self.team:
            raise DomainError("PERMISSION_DENIED", "Workspace differs", 403)
        _, owner = self.actor(user, "dm-stop-" + str(request.nonce))
        body = encode({"stop_questions": request.model_dump(mode="json")})
        external = "x:" + str(request.nonce)
        with self.transaction() as repo:
            binding = self._main_binding(repo, user, owner, request.channel_id)
            old = repo.received(external)
            if old is not None:
                if old.binding_id != binding.id or old.fingerprint != digest(body):
                    raise DomainError("CONFLICT", "Stop request identity differs", 409)
                return DirectStopResult.model_validate_json(old.model_request)
            items = repo.unfinished(binding.id)
            if len(items) > 32:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Direct backlog is unavailable", 503)
            runs: list[UUID] = []
            waiting = 0
            for item in items:
                if "control" in json.loads(item.payload):
                    continue
                if item.state == "prepared" and item.run_id is not None:
                    runs.append(UUID(item.run_id))
                else:
                    item.state = "finished"
                    repo.retire_unsent(item.id)
                    waiting += 1
            result = DirectStopResult(run_ids=tuple(dict.fromkeys(runs)), stopped_waiting=waiting)
            if runs or waiting:
                binding.version += 1
            if not repo.add(
                DirectInput,
                {
                    "id": str(uuid4()),
                    "binding_id": binding.id,
                    "team_id": self.team,
                    "external_id": external,
                    "fingerprint": digest(body),
                    "payload": body,
                    "model_request": result.model_dump_json(),
                    "state": "finished",
                    "created_at": self.models.clock(),
                },
            ):
                raise DomainError("CONFLICT", "Stop request identity differs", 409)
            return result

    def new_conversation(self, team: str, user: str, request: NewDirectConversation) -> bool:
        request = NewDirectConversation.model_validate(request.model_dump())
        if team != self.team:
            raise DomainError("PERMISSION_DENIED", "Workspace differs", 403)
        actor, owner = self.actor(user, "dm-new-" + str(request.nonce))
        workspace = self.models.workspace(actor)
        body = encode({"new_conversation": request.model_dump(mode="json")})
        external = "n:" + str(request.nonce)
        with self.transaction() as repo:
            binding = self._main_binding(repo, user, owner, request.channel_id)
            old = repo.received(external)
            if old is not None:
                if old.binding_id != binding.id or old.fingerprint != digest(body):
                    raise DomainError("CONFLICT", "New conversation request identity differs", 409)
                return False
            if (
                workspace.active_run is not None
                or repo.working(binding.id)
                or repo.pending_output(binding.id)
            ):
                raise DomainError(
                    "MODEL_BUSY", "Wait for the current reply, then try /gpu new again", 409
                )
            repo.finish_waiting(binding.id)
            binding.conversation_id = None
            binding.version += 1
            if not repo.add(
                DirectInput,
                {
                    "id": str(uuid4()),
                    "binding_id": binding.id,
                    "team_id": self.team,
                    "external_id": external,
                    "fingerprint": digest(body),
                    "payload": body,
                    "model_request": "",
                    "state": "finished",
                    "created_at": self.models.clock(),
                },
            ):
                raise DomainError("CONFLICT", "New conversation request identity differs", 409)
            return True

    def _receive(
        self,
        repo: DirectRepository,
        binding: DirectConversation,
        external: str,
        fingerprint: str,
        body: str,
    ) -> bool:
        old = repo.received(external)
        if old is not None:
            if old.fingerprint != fingerprint or old.binding_id != binding.id:
                raise DomainError("CONFLICT", "Slack event identity differs", 409)
            return False
        if repo.backlog(binding.id) >= (32 if external.startswith("i:") else 16):
            raise DomainError(
                "MODEL_UNAVAILABLE", "Conversation has too many pending messages", 503
            )
        created = repo.add(
            DirectInput,
            {
                "id": str(uuid4()),
                "binding_id": binding.id,
                "team_id": self.team,
                "external_id": external,
                "fingerprint": fingerprint,
                "payload": body,
                "model_request": "",
                "run_id": None,
                "state": "queued",
                "created_at": self.models.clock(),
            },
        )
        if not created:
            existing = repo.received(external)
            if (
                existing is None
                or existing.fingerprint != fingerprint
                or existing.binding_id != binding.id
            ):
                raise DomainError("CONFLICT", "Slack event identity differs", 409)
        return created

    def _reply(
        self,
        repo: DirectRepository,
        item: DirectInput,
        binding: DirectConversation,
        text: str,
        *,
        kind: str = "answer",
        choices: tuple[ModelConnectionView, ...] = (),
        run: ModelRunView | None = None,
        label: str = "",
        answer_only: bool = False,
        receipt: str | None = None,
    ) -> None:
        if kind == "answer" and item.run_id is not None:
            repo.retire_progress(item.id)
        payload = reply_body(
            binding,
            text,
            self.portal_url,
            choices=choices,
            run=run,
            model_label=label,
            answer_only=answer_only,
        )
        if receipt is not None:
            payload["text"] = receipt
            payload["blocks"] = [
                {"type": "section", "text": {"type": "plain_text", "text": receipt}}
            ]
        elif self.bookings and run and kind == "answer":
            review = Review.capture(run)
            if review:
                payload["blocks"] = review.blocks(item.id)
                payload["text"] = payload["blocks"][0]["text"]["text"]
        body = encode(payload)
        # A stable input/kind identity is committed before any outbound request.
        repo.add(
            DirectOutput,
            {
                "id": str(uuid4()),
                "input_id": item.id,
                "kind": kind,
                "body": body,
                "fingerprint": digest(body),
                "state": "ready",
                "attempts": 0,
                "available_at": self.models.clock(),
                "message_ts": None,
                "error_code": None,
            },
        )

    def decide_booking(self, click: BookingClick) -> str:
        if not self.bookings or click.team != self.team:
            raise DomainError("PERMISSION_DENIED", "Unexpected workspace", 403)
        actor, owner = self.actor(click.user, "dm-book-" + str(click.input_id))
        with self.transaction() as repo:
            item = repo.input(str(click.input_id))
            if not item or item.state != "finished" or not item.run_id:
                raise DomainError("CONFLICT", "No booking preview", 409)
            binding = repo.binding(item.binding_id)
            output = repo.input_output(item.id, "answer")
            if (
                not binding
                or binding.user_id != click.user
                or binding.channel_id != click.channel
                or binding.owner_id != str(owner)
                or binding.thread_ts != click.thread
                or not output
                or output.state != "delivered"
                or output.message_ts != click.ts
                or not self._valid_body(output, binding)
            ):
                raise DomainError("PERMISSION_DENIED", "Booking delivery differs", 403)
            run_id = UUID(item.run_id)
            conversation_id = binding.conversation_id
            blocks = json.loads(output.body)["blocks"]
        run = self.models.read_run(actor, run_id)
        review = Review.capture(run)
        if not review or run.id != run_id or blocks != review.blocks(str(click.input_id)):
            raise DomainError("CONFLICT", "Booking evidence differs", 409)
        if str(run.conversation_id) != conversation_id:
            return "原对话已切换，请在当前对话重新生成预约预览。"
        return self.bookings.decide(actor, owner, run_id, review, click.confirm)

    def recover(self) -> int:
        with self.transaction() as repo:
            return repo.recover_outputs()

    def next_work(self) -> DirectWork | bool | None:
        with self.transaction() as repo:
            item = repo.next_input()
            if item is None:
                return None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            item = repo.input(item.id, refresh=True)
            if item is None or item.state == "finished":
                return True
        identifier = UUID(item.id)
        try:
            actor, owner = self.actor(binding.user_id, "dm-input-" + item.id)
            if str(owner) != binding.owner_id:
                raise DomainError("PERMISSION_DENIED", "Direct conversation identity changed", 403)
            if (
                (self.changes or self.bookings)
                and item.external_id.startswith("e:")
                and binding.purpose == "resources"
                and item.state == "queued"
            ):
                message = DirectMessage(
                    team_id=self.team,
                    user_id=binding.user_id,
                    channel_id=binding.channel_id,
                    thread_ts=binding.thread_ts,
                    event_id=item.external_id[2:],
                    **json.loads(item.payload),
                )
                edit = parse_edit(message, actor) if self.changes else None
                split = split_order(message) if self.bookings else None
                if edit or split:
                    # Direct commands consume only the signed DM itself. Never execute
                    # an interpretation of text generated by a model or a tool.
                    with self.transaction(timeout_ms=35000) as repo:
                        locked = repo.binding(binding.id)
                        saved = repo.input(item.id, refresh=True)
                        if not saved or saved.state != "queued":
                            return True
                        if (
                            not locked
                            or locked.purpose != "resources"
                            or locked.owner_id != str(owner)
                            or locked.user_id != message.user_id
                            or locked.channel_id != message.channel_id
                            or locked.thread_ts != message.thread_ts
                            or locked.version != binding.version
                            or saved.binding_id != locked.id
                            or saved.fingerprint != digest(encode(message.model_dump(mode="json")))
                            or saved.payload != item.payload
                        ):
                            raise DomainError(
                                "PERMISSION_DENIED", "Direct edit binding changed", 403
                            )
                        if split and self.bookings:
                            receipt = split.submit(self.bookings, actor, owner, identifier)
                        else:
                            assert self.changes and edit
                            receipt = self.changes.submit(actor, owner, identifier, edit)
                        self._reply(repo, saved, locked, receipt, receipt=receipt, answer_only=True)
                        saved.state = "finished"
                    return True
            connections = tuple(
                c
                for c in self.models.workspace(actor).connections
                if c.enabled and (c.owned or c.shared)
            )
            payload = json.loads(item.payload)
            explanation = payload.get("role_explanation") is True
            if item.state == "prepared":
                return DirectWork(
                    identifier, actor, owner, AskModel.model_validate_json(item.model_request)
                )
            if "control" in payload:
                self._control(
                    identifier, DirectControl.model_validate(payload["control"]), connections
                )
                return True
            with self.transaction() as repo:
                item = repo.input(str(identifier))
                assert item is not None
                binding = repo.binding(item.binding_id)
                assert binding is not None
                item = repo.input(item.id, refresh=True)
                if item is None or item.state == "finished":
                    return True
                if binding.connection_id is None and len(connections) == 1:
                    binding.connection_id = str(connections[0].id)
                    binding.version += 1
                    if repo.earlier_waiting(item):
                        # A portal connection may have become usable since the earlier
                        # question. Wake that saved question before the newer one.
                        return True
                if binding.connection_id is None:
                    if not connections:
                        item.state = "finished"
                        self._reply(
                            repo,
                            item,
                            binding,
                            "Connect a model in the Aris portal, then send your question again.",
                        )
                    else:
                        item.state = "waiting_model"
                        self._reply(
                            repo,
                            item,
                            binding,
                            (
                                "Choose a model below. Your question is saved "
                                "and will be answered after selection."
                            ),
                            kind="choose_model",
                            choices=connections,
                        )
                    return True
                connection = next(
                    (c for c in connections if str(c.id) == binding.connection_id), None
                )
                if connection is None:
                    binding.connection_id = None
                    binding.conversation_id = None
                    binding.version += 1
                    item.state = "finished"
                    self._reply(
                        repo,
                        item,
                        binding,
                        "This model is no longer available. Choose a model for a new conversation.",
                        choices=connections,
                    )
                    return True
                conversation = binding.conversation_id
                binding_version = binding.version
                connection_id = binding.connection_id
                purpose = binding.purpose
            version = None
            ended = False
            if conversation is not None and not explanation:
                current = self.models.read_conversation(actor, UUID(conversation))
                ended = current.conversation.ending is not None and current.can_restart is True
                if not current.can_continue and not ended:
                    raise DomainError("MODEL_CONVERSATION_CHANGED", "Start a new conversation", 409)
                if not ended:
                    version = current.conversation.version
            request = AskModel(
                connection_id=UUID(connection_id),
                client_request_id=identifier,
                prompt=payload["text"],
                purpose="resources" if explanation else purpose,
                conversation_id=UUID(conversation)
                if conversation and not ended and not explanation
                else None,
                expected_version=version,
                role_dialogue=RoleDialogueSettings(roles=("vega", "lyra", "nova"))
                if explanation
                else None,
            )
            with self.transaction() as repo:
                item = repo.input(str(identifier))
                assert item is not None
                binding = repo.binding(item.binding_id)
                item = repo.input(item.id, refresh=True)
                if item is None or item.state == "finished":
                    return True
                if (
                    binding is None
                    or binding.owner_id != str(owner)
                    or binding.version != binding_version
                    or binding.conversation_id != conversation
                    or binding.connection_id != connection_id
                    or binding.purpose != purpose
                ):
                    raise DomainError("CONFLICT", "Direct conversation binding changed", 409)
                if ended:
                    binding.conversation_id = None
                    binding.version += 1
                item.model_request = request.model_dump_json()
                item.state = "prepared"
            return DirectWork(identifier, actor, owner, request)
        except DomainError as error:
            self.fail_input(identifier, error)
            return True

    def _control(
        self, identifier: UUID, command: DirectControl, connections: tuple[ModelConnectionView, ...]
    ) -> None:
        with self.transaction() as repo:
            item = repo.input(str(identifier))
            assert item is not None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            item.state = "finished"
            if binding.version != command.version:
                self._reply(
                    repo,
                    item,
                    binding,
                    (
                        "These controls are from an earlier conversation. "
                        "Use the latest reply's controls."
                    ),
                )
                return
            choices: tuple[ModelConnectionView, ...] = ()
            if command.action == "models":
                binding.connection_id = None
                binding.conversation_id = None
                choices = connections
                text = "Choose the model for your next conversation."
                if not choices:
                    text = "No model is available. Connect one in the Aris portal."
            elif command.action == "model":
                selected = next((c for c in connections if c.id == command.connection_id), None)
                if selected is None:
                    self._reply(
                        repo,
                        item,
                        binding,
                        "This model is unavailable. Choose from the current connections.",
                        choices=connections,
                    )
                    return
                binding.connection_id = str(selected.id)
                binding.conversation_id = None
                text = "Model selected: " + selected.label + ". You can keep chatting here."
            elif command.action == "purpose" and command.purpose is not None:
                binding.purpose = command.purpose
                binding.conversation_id = None
                text = (
                    "New resource conversation started."
                    if command.purpose == "resources"
                    else "New general conversation started. Resource tools are disabled."
                )
            elif command.action == "new":
                binding.conversation_id = None
                text = "New conversation started. Previous conversations remain in the portal."
            else:
                raise DomainError("VALIDATION_ERROR", "Invalid direct assistant control", 422)
            binding.version += 1
            self._reply(repo, item, binding, text, choices=choices)

    def bind_run(self, work: DirectWork, run: ModelRunView) -> bool:
        with self.transaction() as repo:
            item = repo.input(str(work.identifier))
            assert item is not None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            item = repo.input(item.id, refresh=True)
            assert item is not None
            if item.state == "finished" and binding.owner_id == str(work.owner):
                return False
            if (
                binding.owner_id != str(work.owner)
                or item.state != "prepared"
                or item.model_request != work.request.model_dump_json()
            ):
                raise DomainError("CONFLICT", "Direct message binding changed", 409)
            item.run_id = str(run.id)
            if work.request.role_dialogue is None:
                binding.conversation_id = str(run.conversation_id)
            return True

    def _direct_order(
        self,
        repo: DirectRepository,
        binding: DirectConversation,
        item: DirectInput,
        work: DirectWork,
        run: ModelRunView,
        review: Review,
    ) -> DirectOrder | None:
        if (
            item.state != "prepared"
            or item.run_id != str(run.id)
            or item.model_request != work.request.model_dump_json()
            or work.request.client_request_id != work.identifier
            or binding.user_id != work.actor.subject.external_id
            or binding.owner_id != str(work.owner)
            or not run.conversation_id
            or binding.conversation_id != str(run.conversation_id)
            or binding.connection_id != str(run.connection_id)
            or binding.purpose != "resources"
            or run.role_dialogue is not None
        ):
            return None
        recent = repo.recent_inputs(item)
        if not recent or recent[0].id != item.id:
            return None
        messages: tuple[tuple[str, datetime], ...] = ()
        for offset, row in enumerate(recent):
            if not row.external_id.startswith("e:") or not row.run_id:
                break
            source = run
            if offset:
                output = repo.input_output(row.id, "answer")
                if (
                    row.state != "finished"
                    or not output
                    or output.state != "delivered"
                    or not run.turn_index
                    or offset > run.context_turns
                    or utc(item.created_at) - utc(row.created_at) > timedelta(minutes=5)
                ):
                    break
                source = self.models.read_run(work.actor, UUID(row.run_id))
                if (
                    source.state != "completed"
                    or source.source_access
                    or source.conversation_id != run.conversation_id
                    or source.turn_index != run.turn_index - offset
                    or source.connection_id != run.connection_id
                    or any(e.tool == "nova.reservations.create_preview" for e in source.evidence)
                ):
                    break
            payload = json.loads(row.payload)
            message = DirectMessage(
                team_id=self.team,
                user_id=binding.user_id,
                channel_id=binding.channel_id,
                thread_ts=binding.thread_ts,
                event_id=row.external_id[2:],
                **payload,
            )
            if row.fingerprint != digest(encode(message.model_dump(mode="json"))):
                return None
            prompt = message.text
            try:
                sent = datetime.fromtimestamp(float(payload["ts"]), UTC)
            except (OverflowError, OSError, ValueError):
                break
            if (
                prompt != source.prompt
                or abs((sent - utc(row.created_at)).total_seconds()) > 300
                or (messages and sent >= messages[0][1])
            ):
                break
            messages = ((prompt, sent), *messages)
            selection = explicit_order(messages, review)
            if selection:
                return DirectOrder(sent_at=sent, selection=selection)
        return None

    def finish_input(self, work: DirectWork, run: ModelRunView) -> None:
        owner = self.models.current_owner(work.actor)
        if owner != work.owner:
            raise DomainError("PERMISSION_DENIED", "Direct conversation identity changed", 403)
        connection = next(
            (c for c in self.models.workspace(work.actor).connections if c.id == run.connection_id),
            None,
        )
        label = (connection.label + " · " + connection.model) if connection else "Previous model"
        review = Review.capture(run) if self.bookings else None
        # Serialize the decision against stop/reset and new turns. The command has
        # its own transaction and durable per-run key, including on inbox recovery.
        with self.transaction(timeout_ms=35000 if review else 6000) as repo:
            item = repo.input(str(work.identifier))
            assert item is not None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            item = repo.input(item.id, refresh=True)
            assert item is not None
            if item.state == "finished":
                return
            receipt = None
            if review and self.bookings:
                order = self._direct_order(repo, binding, item, work, run, review)
                if order:
                    receipt = self.bookings.decide(
                        work.actor, owner, run.id, review, True, order=order
                    )
            text = (
                run.answer
                if run.state == "completed"
                else daily_budget_error_text(run.error_code)
                or {
                    "cancelled": "This answer was stopped. You can send another question.",
                    "interrupted": (
                        "This answer was interrupted by a service restart. "
                        "It was not automatically sent again. Please resend your question."
                    ),
                }.get(
                    run.state,
                    (
                        "This answer could not be completed. "
                        "Check the model connection in the portal and try again."
                    ),
                )
            )
            self._reply(repo, item, binding, text, run=run, label=label, receipt=receipt)
            item.state = "finished"

    def fail_input(self, identifier: UUID, error: DomainError) -> None:
        with self.transaction() as repo:
            item = repo.input(str(identifier))
            assert item is not None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            item = repo.input(item.id, refresh=True)
            assert item is not None
            if item.state == "finished":
                return
            item.state = "finished"
            if item.run_id is not None:
                repo.retire_progress(item.id)
            if error.code in {"PERMISSION_DENIED", "NOT_FOUND"} or error.status == 401:
                return
            message = (
                "This question could not start. "
                "Check your connection in the portal, then try again."
            )
            if error.code == "MODEL_CONVERSATION_CHANGED":
                message = "This conversation changed. Use New conversation below to continue."
            elif error.code == "CONFLICT":
                message = (
                    "Another answer is running. Wait for it to finish or stop it "
                    "in the portal, then send this question again."
                )
            budget_message = daily_budget_error_text(error.code)
            self._reply(
                repo, item, binding, budget_message or message, answer_only=bool(budget_message)
            )

    def claim_delivery(self) -> DirectDelivery | None:
        with self.transaction() as repo:
            row = repo.next_output(self.models.clock())
            if row is None:
                return None
            item = repo.input(row.input_id)
            assert item is not None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            return self._claim(repo, row, item, binding)

    def progress_delivery(self, work: DirectWork) -> DirectDelivery | None:
        actor, owner = self.actor(
            work.actor.subject.external_id, "dm-progress-" + str(work.identifier)
        )
        if owner != work.owner or actor.subject != work.actor.subject:
            raise DomainError("PERMISSION_DENIED", "Direct progress owner changed", 403)
        with self.transaction() as repo:
            item = repo.input(str(work.identifier))
            if item is None:
                return None
            binding = repo.binding(item.binding_id)
            if (
                binding is None
                or binding.owner_id != str(owner)
                or item.model_request != work.request.model_dump_json()
            ):
                raise DomainError("PERMISSION_DENIED", "Direct progress binding differs", 403)
            if item.state != "prepared" or item.run_id is None:
                return None
            self._reply(repo, item, binding, "正在思考…", kind="progress", answer_only=True)
            row = repo.input_output(item.id, "progress")
            assert row is not None
            if row.state != "ready" or utc(row.available_at) > self.models.clock():
                return None
            return self._claim(repo, row, item, binding)

    @staticmethod
    def _valid_body(row: DirectOutput, binding: DirectConversation) -> bool:
        try:
            body = json.loads(row.body)
            return (
                digest(row.body) == row.fingerprint
                and body.get("channel") == binding.channel_id
                and body.get("thread_ts", "") == binding.thread_ts
            )
        except (ValueError, TypeError, AttributeError):
            return False

    def _update_target(
        self, repo: DirectRepository, row: DirectOutput, binding: DirectConversation
    ) -> str | None:
        if row.kind != "answer":
            return None
        progress = repo.input_output(row.input_id, "progress")
        if progress is None or progress.state != "delivered":
            return None
        if (
            not self._valid_body(progress, binding)
            or not progress.message_ts
            or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,12}", progress.message_ts)
        ):
            raise DomainError("PERMISSION_DENIED", "Direct progress receipt differs", 403)
        return progress.message_ts

    def _claim(
        self,
        repo: DirectRepository,
        row: DirectOutput,
        item: DirectInput,
        binding: DirectConversation,
    ) -> DirectDelivery | None:
        if not self._valid_body(row, binding) or (
            row.kind == "progress" and item.state != "prepared"
        ):
            row.state, row.error_code = "failed", "DELIVERY_CHANGED"
            return None
        try:
            target = self._update_target(repo, row, binding)
        except DomainError:
            row.state, row.error_code = "failed", "DELIVERY_CHANGED"
            return None
        row.state = "sending"
        row.attempts += 1
        return DirectDelivery(UUID(row.id), binding.channel_id, json.loads(row.body), target)

    def authorize_delivery(self, delivery: DirectDelivery) -> None:
        with self.transaction() as repo:
            row = repo.output(str(delivery.identifier))
            assert row is not None
            item = repo.input(row.input_id)
            assert item is not None
            binding = repo.binding(item.binding_id)
            assert binding is not None
            if delivery.update_ts != self._update_target(repo, row, binding):
                raise DomainError("PERMISSION_DENIED", "Direct update target differs", 403)
        actor, owner = self.actor(binding.user_id, "dm-delivery-" + str(delivery.identifier))
        if (
            str(owner) != binding.owner_id
            or row.state != "sending"
            or digest(encode(delivery.body)) != row.fingerprint
            or delivery.channel != binding.channel_id
            or not self._valid_body(row, binding)
        ):
            raise DomainError("PERMISSION_DENIED", "Direct delivery identity differs", 403)
        if item.run_id is not None:
            run = self.models.read_run(actor, UUID(item.run_id))
            if row.kind == "progress" and (
                item.state != "prepared" or run.state not in {"pending", "running"}
            ):
                raise DomainError("PROGRESS_NOT_NEEDED", "This question has already finished", 409)

    def finish_delivery(
        self,
        identifier: UUID,
        receipt: TransportReceipt | None = None,
        error: NotificationDeliveryError | None = None,
    ) -> None:
        with self.transaction() as repo:
            row = repo.output(str(identifier))
            if row is None or row.state != "sending":
                return
            if receipt is not None:
                row.state = "delivered"
                row.message_ts = receipt.message_ref
                row.error_code = None
            elif error is not None:
                row.error_code = error.code
                if error.outcome_unknown:
                    row.state = "uncertain"
                elif error.retryable and row.attempts < 5:
                    row.state = "ready"
                    row.available_at = self.models.clock() + timedelta(
                        seconds=max(error.retry_after, min(60, 2**row.attempts))
                    )
                else:
                    row.state = "failed"
            else:
                row.state = "failed"
                row.error_code = "RECIPIENT_CHANGED"

    def next_delivery_at(self) -> datetime | None:
        with self.transaction() as repo:
            value = repo.next_output_at()
            return utc(value) if value is not None else None
