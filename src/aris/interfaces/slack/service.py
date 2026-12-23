import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from functools import partial
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import ExternalSubject
from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.assistant_contracts import assistant_command, assistant_interaction
from aris.interfaces.slack.assistant_relay import SlackAssistantRelay
from aris.interfaces.slack.client import ModalPublisher, SlackClient, SlackDeliveryError
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.direct_contracts import direct_interaction, direct_message
from aris.interfaces.slack.home import (
    DETAILS_ACTION,
    details_view,
    loading_details_view,
    unavailable_details_view,
)
from aris.interfaces.slack.home_reservations import HomeReservationSource
from aris.interfaces.slack.idle_reclaim import (
    SlackIdleNoticeTransport,
    SlackIdleRuntime,
    handles_idle,
    idle_response,
)
from aris.interfaces.slack.presentation import resource_text
from aris.interfaces.slack.repo import SlackRepository
from aris.interfaces.slack.reservation_changes import SlackReservationChanges
from aris.interfaces.slack.reservation_drafts import SlackReservationDrafts
from aris.interfaces.slack.reservation_forms import FORM_CALLBACK
from aris.interfaces.slack.reservations import SlackReservationQueries
from aris.interfaces.slack.schemas import (
    EventEnvelope,
    GpuSelection,
    Interaction,
    SlackReply,
    SlashCommand,
)
from aris.interfaces.slack.security import require_workspace, verify_request
from aris.interfaces.slack.usage import SlackUsageQueries
from aris.interfaces.slack.usage_modal import UsageModalAdapter
from aris.interfaces.slack.user_commands import SlackCommandAdapter
from aris.modules.vega.service import VegaService

logger = logging.getLogger(__name__)


def json_object(raw: bytes | str) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def form_fields(body: bytes) -> dict[str, str]:
    values = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=64)
    if any(len(v) != 1 for v in values.values()):
        raise ValueError("duplicate form field")
    return {key: value[0] for key, value in values.items()}


class SlackService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        config: SlackSettings,
        vega: VegaService,
        modal_publisher: ModalPublisher | None = None,
        *,
        command_adapter: SlackCommandAdapter | None = None,
        reservation_queries: SlackReservationQueries | None = None,
        reservation_drafts: SlackReservationDrafts | None = None,
        home_reservations: HomeReservationSource | None = None,
        usage_queries: SlackUsageQueries | None = None,
        assistant: SlackAssistant | None = None,
        slack_idle: SlackIdleRuntime | None = None,
    ) -> None:
        self.sessions = sessions
        self.config = config
        self.vega = vega
        self.modal = modal_publisher or SlackClient(config)
        self.command_adapter = command_adapter
        self.reservation_queries = reservation_queries
        self.reservation_drafts = reservation_drafts
        self.home_reservations = home_reservations
        self.usage_queries = usage_queries
        self.assistant = assistant
        self.slack_idle = slack_idle
        self.idle_transport = SlackIdleNoticeTransport(config)
        self.assistant_relay = (
            SlackAssistantRelay(config.assistant_relay_url)
            if config.assistant_relay_url and assistant is None
            else None
        )
        self.usage_modal = (
            UsageModalAdapter(usage_queries.queries, self.modal) if usage_queries else None
        )
        if usage_queries is not None:
            usage_queries.validate_configuration(config)
        if home_reservations is not None:
            home_reservations.validate_configuration(config)
        if command_adapter is not None:
            command_adapter.validate_configuration(config)
        if reservation_queries is not None:
            reservation_queries.validate_configuration(config)
        if reservation_drafts is not None:
            reservation_drafts.validate_configuration(config)

    def command(
        self,
        body: bytes,
        timestamp: str | None,
        signature: str | None,
        request_id: str,
        *,
        assistant_only: bool = False,
    ) -> SlackReply:
        received = time.monotonic()
        verify_request(self.config, body, timestamp, signature)
        try:
            command = SlashCommand.model_validate(form_fields(body))
        except (ValueError, ValidationError) as exc:
            raise DomainError("VALIDATION_ERROR", "Invalid Slack command", 422) from exc
        require_workspace(self.config, command.team_id)
        if assistant_command(command.command, command.text):
            if self.assistant is not None:
                return self.assistant.command(command, request_id, received)
            if self.assistant_relay is not None:
                return self.assistant_relay.forward(
                    body,
                    timestamp,
                    signature,
                    "commands",
                    content_type="application/x-www-form-urlencoded",
                )
            raise DomainError(
                "MODEL_UNAVAILABLE", "The assistant is not enabled; use the portal", 503
            )
        if assistant_only:
            raise DomainError("NOT_FOUND", "Assistant entry was not found", 404)
        operation = command.text.split(maxsplit=1)
        if command.command == "/gpu" and operation and operation[0].lower() == "usage":
            if self.usage_queries is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Personal usage queries are not enabled", 503
                )
            return self.usage_queries.read(command, request_id)
        if (
            command.command == "/gpu"
            and operation
            and operation[0].lower() in {"reserve", "cancel", "release", "extend"}
        ):
            if self.reservation_drafts is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Reservation changes are not enabled", 503
                )
            return self.reservation_drafts.start(command, body, request_id, received)
        if command.command == "/gpu" and command.text.strip().lower() == "mine":
            if self.reservation_queries is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Personal reservation queries are not enabled", 503
                )
            return self.reservation_queries.mine(command, request_id)
        if command.command != "/gpu":
            text = "当前支持 /gpu status 查询资源观测。"
        elif command.text.strip().lower() in {"", "status", "list"}:
            text = resource_text(self.vega.status())
        else:
            text = self.command_guide()
            if command.text.strip().lower() not in {"help", "帮助", "?"}:
                text = "未识别这条指令，可使用以下入口：\n\n" + text
        return SlackReply({"response_type": "ephemeral", "text": text})

    def command_guide(self) -> str:
        lines = ["*ARIS 指令*", "`/gpu status` · 查看节点及 GPU 观测"]
        if self.reservation_queries is not None:
            lines.append("`/gpu mine` · 查看本人预约，并核对延长、取消或释放")
        if self.reservation_drafts is not None:
            lines.append("`/gpu reserve` · 打开预约表单，核对后保存")
        if self.usage_queries is not None:
            lines.append("`/gpu usage <node> [today|week]` · 查看本人已记录用量")
        if self.assistant is not None or self.assistant_relay is not None:
            lines.extend(
                (
                    "`/gpu ask 问题` · 打开资源助手表单",
                    "`/gpu chat 问题` · 打开通用对话表单",
                )
            )
        if self.assistant_relay is not None or (
            self.assistant is not None and self.assistant.direct is not None
        ):
            lines.extend(
                (
                    "",
                    "*Bot 主私聊* · 已开放账号可直接发消息连续对话",
                    "`/gpu new` · 新开对话，保留当前模型及用途",
                    "`/gpu settings` · 修改模型及对话用途",
                    "`/gpu explain 问题` · Vega、Lyra、Nova 各说明一次，共用一次预算",
                    "`/gpu stop` · 停止当前回答及等待问题，不停止 GPU 程序",
                )
            )
        lines.extend(("", "`/gpu help` · 查看此说明", "各项操作仍按当前账号权限核对。"))
        return "\n".join(lines)

    def event(
        self,
        body: bytes,
        content_type: str,
        timestamp: str | None,
        signature: str | None,
        request_id: str,
        *,
        assistant_only: bool = False,
    ) -> SlackReply:
        received = time.monotonic()
        verify_request(self.config, body, timestamp, signature)
        try:
            media_type = content_type.split(";", 1)[0].lower().strip()
            if media_type == "application/json":
                payload = json_object(body)
                if payload.get("type") == "url_verification":
                    if assistant_only:
                        raise DomainError("NOT_FOUND", "Assistant callback was not found", 404)
                    challenge = payload.get("challenge")
                    if not isinstance(challenge, str) or not 1 <= len(challenge) <= 512:
                        raise ValueError("invalid challenge")
                    return SlackReply({"challenge": challenge})
                envelope = EventEnvelope.model_validate(payload)
                require_workspace(self.config, envelope.team_id)
                if envelope.type != "event_callback":
                    raise ValueError("unsupported envelope")
                if direct_message(payload):
                    if self.assistant is not None:
                        return self.assistant.direct_message(payload)
                    if self.assistant_relay is not None:
                        return self.assistant_relay.forward(
                            body, timestamp, signature, "events", content_type=content_type
                        )
                if assistant_only:
                    raise DomainError("NOT_FOUND", "Assistant callback was not found", 404)
                event = envelope.event
                home_user = (
                    event.user
                    if event.type == "app_home_opened"
                    and event.tab == "home"
                    and not event.bot_id
                    and not event.subtype
                    else None
                )
                self._receive(
                    envelope.team_id,
                    "e:" + envelope.event_id,
                    payload,
                    event.type,
                    home_user,
                    request_id,
                )
            elif media_type == "application/x-www-form-urlencoded":
                payload = json_object(form_fields(body)["payload"])
                interaction = Interaction.model_validate(payload)
                require_workspace(self.config, interaction.team.id)
                if handles_idle(interaction):
                    if self.slack_idle is not None:
                        return idle_response(
                            self.slack_idle, interaction, payload, self.idle_transport, self.modal
                        )
                    if self.assistant_relay is not None and not assistant_only:
                        return self.assistant_relay.forward(
                            body, timestamp, signature, "events", content_type=content_type
                        )
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE", "Idle responses are unavailable", 503
                    )
                if assistant_interaction(payload):
                    if self.assistant is not None:
                        if direct_interaction(payload):
                            return self.assistant.direct_control(payload)
                        return self.assistant.interact(interaction, payload, request_id)
                    if self.assistant_relay is not None:
                        return self.assistant_relay.forward(
                            body, timestamp, signature, "events", content_type=content_type
                        )
                    raise DomainError("MODEL_UNAVAILABLE", "The assistant is not enabled", 503)
                if assistant_only:
                    raise DomainError("NOT_FOUND", "Assistant callback was not found", 404)
                if UsageModalAdapter.handles(interaction, payload):
                    if self.usage_modal is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE",
                            "Personal usage callbacks are not enabled",
                            503,
                        )
                    return self.usage_modal.interact(interaction, payload, request_id, received)
                view = payload.get("view")
                if SlackReservationChanges.handles(interaction, payload):
                    if (
                        self.reservation_drafts is None
                        or self.reservation_drafts.change_forms is None
                    ):
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Owner reservation forms are not enabled", 503
                        )
                    return self.reservation_drafts.change_forms.interact(
                        body, payload, interaction, request_id, received
                    )
                if isinstance(view, dict) and view.get("callback_id") == FORM_CALLBACK:
                    if self.reservation_drafts is None or self.reservation_drafts.forms is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Reservation forms are not enabled", 503
                        )
                    return self.reservation_drafts.forms.interact(
                        body, payload, interaction, request_id
                    )
                owned_view = isinstance(view, dict) and view.get("callback_id") in {
                    "aris.command.confirmation",
                    "aris.command.status",
                    "aris.reservation.preparing",
                }
                if owned_view and interaction.type == "view_closed":
                    return SlackReply({"ok": True})
                if SlackCommandAdapter.handles(interaction) or owned_view:
                    if self.command_adapter is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "User command callbacks are not enabled", 503
                        )
                    return self.command_adapter.interact(body, payload, interaction, request_id)
                home_user = (
                    interaction.user.id
                    if (
                        interaction.type == "block_actions"
                        and any(
                            action.action_id == "refresh_home" for action in interaction.actions
                        )
                    )
                    else None
                )
                fingerprint = self._fingerprint(payload)
                detail_actions = [
                    action
                    for action in interaction.actions
                    if action.action_id.startswith(DETAILS_ACTION)
                ]
                selection = None
                if detail_actions:
                    if len(interaction.actions) != 1 or interaction.type != "block_actions":
                        raise ValueError("details require one block action")
                    if not interaction.trigger_id or detail_actions[0].value is None:
                        raise ValueError("details require trigger and resource selection")
                    selection = GpuSelection.model_validate_json(detail_actions[0].value)
                created = self._receive(
                    interaction.team.id,
                    "i:" + fingerprint,
                    payload,
                    interaction.type,
                    home_user,
                    request_id,
                )
                if created and selection is not None and interaction.trigger_id is not None:
                    return SlackReply(
                        {"ok": True},
                        after_ack=partial(
                            self._details,
                            selection,
                            interaction.trigger_id.get_secret_value(),
                            interaction.team.id,
                            interaction.user.id,
                            request_id,
                            received,
                        ),
                    )
            else:
                raise DomainError("UNSUPPORTED_MEDIA_TYPE", "Unsupported Slack media type", 415)
        except (ValueError, KeyError, ValidationError) as exc:
            raise DomainError("VALIDATION_ERROR", "Invalid Slack event", 422) from exc
        return SlackReply({"ok": True})

    @staticmethod
    def _fingerprint(payload: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()

    def _receive(
        self,
        team_id: str,
        external_id: str,
        payload: dict[str, Any],
        kind: str,
        home_user: str | None,
        request_id: str,
    ) -> bool:
        now = datetime.now(UTC)
        fingerprint = self._fingerprint(payload)
        with self.sessions.begin() as session:
            repo = SlackRepository(session)
            receipt, created = repo.receive(team_id, external_id, fingerprint, kind, now)
            if receipt.fingerprint != fingerprint:
                raise DomainError("CONFLICT", "Slack event ID has different content", 409)
            if not created:
                return False
            if home_user:
                repo.add_home_job(receipt, home_user, now)
            session.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=team_id,
                    action="slack.event.received",
                    target=home_user or kind,
                    request_id=request_id,
                    recorded_at=now,
                    changes={"kind": kind, "home_job_created": bool(home_user)},
                )
            )
        return True

    def _details(
        self,
        selection: GpuSelection,
        trigger: str,
        team: str,
        user: str,
        request_id: str,
        received: float,
    ) -> None:
        error_code = ""
        try:
            if time.monotonic() - received >= 2.5:
                raise SlackDeliveryError("trigger_expired_locally", retryable=False)
            # Consume the short-lived trigger before querying the database.
            # A native loading modal is then updated outside the trigger deadline.
            handle = self.modal.open_modal(trigger, loading_details_view())
            try:
                snapshot = self.vega.resource_status()
                entry = next(
                    (item for item in snapshot.nodes if item.node.node_id == selection.node_id),
                    None,
                )
                gpu = (
                    next(
                        (item for item in entry.node.gpus if item.gpu_uuid == selection.gpu_uuid),
                        None,
                    )
                    if entry
                    else None
                )
                if entry is None or gpu is None:
                    error_code = "resource_not_found"
                    view = unavailable_details_view(
                        "No observation exists for this node or GPU. Refresh Home."
                    )
                else:
                    reservations = (
                        self.home_reservations.snapshot(
                            ExternalSubject(provider="slack", namespace=team, external_id=user),
                            snapshot,
                        )
                        if self.home_reservations is not None
                        else None
                    )
                    view = details_view(entry, gpu, reservations)
            except Exception:
                error_code = "dependency_unavailable"
                view = unavailable_details_view(
                    "Resource observations could not be loaded. "
                    "Current metrics are unknown; please try again."
                )
            self.modal.update_modal(handle, view)
        except SlackDeliveryError as exc:
            error_code = exc.code
        except Exception:
            error_code = "delivery_unavailable"
        try:
            with self.sessions.begin() as session:
                session.add(
                    AuditEntry(
                        id=str(uuid4()),
                        actor=team + ":" + user,
                        action="slack.details.failed" if error_code else "slack.details.opened",
                        target=selection.node_id,
                        request_id=request_id,
                        recorded_at=datetime.now(UTC),
                        changes={"error_code": error_code},
                    )
                )
        except Exception as exc:
            logger.warning("slack_details_audit failure_type=%s", type(exc).__name__)
