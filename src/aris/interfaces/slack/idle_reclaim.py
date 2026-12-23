"""Private idle warnings and responses bound to the delivered Slack message."""

import logging
import re
from datetime import datetime
from functools import partial
from html import escape
from typing import Any, Literal, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from aris.core.access.schemas import ExternalSubject
from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError, TransportReceipt
from aris.interfaces.slack.client import ModalPublisher, SlackDeliveryError
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.slack.message_transport import send_message_payload, update_message_payload
from aris.interfaces.slack.schemas import Interaction, SlackReply

_LOG = logging.getLogger(__name__)
_PREFIX = "aris.idle_reclaim."
Choice = Literal["keep", "extend", "release"]
_LABELS: dict[Choice, str] = {"keep": "仍在使用", "extend": "延长宽限", "release": "立即释放"}


class SlackIdleRuntime(Protocol):
    async def start(self) -> None: ...

    async def close(self) -> None: ...

    def respond(
        self,
        *,
        subject: ExternalSubject,
        notice_id: UUID,
        receipt: TransportReceipt,
        choice: Choice,
    ) -> str:
        """Commit once after matching current owner, receipt, version and deadline."""
        ...


def _plain(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def _button(action: Choice, notice_id: UUID, resource: str) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "text": _plain(_LABELS[action]),
        "action_id": _PREFIX + action,
        "value": str(notice_id),
    }
    if action == "release":
        button["confirm"] = {
            "title": _plain("立即释放预约？"),
            "text": _plain(f"{resource} 的剩余时段将开放预约。运行中的程序不受影响。"),
            "confirm": _plain("确认释放"),
            "deny": _plain("返回"),
            "style": "danger",
        }
    elif action == "keep":
        button["style"] = "primary"
    return button


def _body(channel: str, text: str) -> dict[str, Any]:
    return {
        "channel": channel,
        "text": escape(text, quote=False),
        "blocks": [{"type": "section", "text": _plain(text)}],
        "mrkdwn": False,
        "parse": "none",
        "link_names": False,
        "unfurl_links": False,
        "unfurl_media": False,
    }


class SlackIdleNoticeTransport:
    def __init__(self, config: SlackSettings, *, transport: httpx.BaseTransport | None = None):
        self.config, self.transport = config, transport

    def send(
        self,
        *,
        target: ExternalSubject,
        notice_id: UUID,
        node_id: str,
        gpu_index: int,
        end_at: datetime,
        timezone: str,
        observation_seconds: int,
        grace_seconds: int,
    ) -> TransportReceipt:
        if not self.config.configured:
            raise NotificationDeliveryError("SLACK_UNCONFIGURED")
        if (
            target.provider != "slack"
            or target.namespace != self.config.team_id
            or not re.fullmatch(r"[UW][A-Z0-9]{1,127}", target.external_id)
        ):
            raise NotificationDeliveryError("SLACK_RECIPIENT_INVALID")
        if (
            end_at.utcoffset() is None
            or not 1 <= len(node_id) <= 128
            or not node_id.isprintable()
            or gpu_index < 0
            or any(n <= 0 or n % 60 for n in (observation_seconds, grace_seconds))
        ):
            raise NotificationDeliveryError("SLACK_NOTICE_INVALID")
        try:
            end = end_at.astimezone(ZoneInfo(timezone))
        except (ZoneInfoNotFoundError, ValueError):
            raise NotificationDeliveryError("SLACK_NOTICE_INVALID") from None
        resource = f"{node_id} · GPU {gpu_index}"
        text = (
            f"{resource} 已连续空闲 {observation_seconds // 60} 分钟。\n"
            f"预约结束时间为 {end:%Y-%m-%d %H:%M:%S %Z}（{timezone}）。\n"
            f"如果接下来 {grace_seconds // 60} 分钟仍然空闲且未回应，"
            "系统将释放这张卡的剩余预约，不会停止程序。\n"
            f"选择「仍在使用」会重新计时，也可延长一次宽限期（{grace_seconds // 60} 分钟）。"
        )
        body = _body(target.external_id, text)
        body["blocks"].append(
            {
                "type": "actions",
                "block_id": _PREFIX + str(notice_id),
                "elements": [_button(key, notice_id, resource) for key in _LABELS],
            }
        )
        return send_message_payload(self.config, body, transport=self.transport)

    def feedback(self, receipt: TransportReceipt, choice: Choice, text: str) -> None:
        """After commit and ACK. Never overwrite a newer decision with a late extension."""
        body = _body(receipt.channel_ref, text)
        try:
            if choice == "extend":
                body["thread_ts"] = receipt.message_ref
                send_message_payload(
                    self.config,
                    body,
                    transport=self.transport,
                    expected_channel=receipt.channel_ref,
                )
            else:
                update_message_payload(
                    self.config,
                    body,
                    message_ts=receipt.message_ref,
                    expected_channel=receipt.channel_ref,
                    transport=self.transport,
                )
        except NotificationDeliveryError as error:
            _LOG.warning("Slack idle response display unavailable: %s", error.code)


def handles_idle(interaction: Interaction) -> bool:
    return any(action.action_id.startswith(_PREFIX) for action in interaction.actions)


def _unavailable(modal: ModalPublisher, trigger: str) -> None:
    try:
        modal.open_modal(
            trigger,
            {
                "type": "modal",
                "title": _plain("无法处理这条提醒"),
                "close": _plain("关闭"),
                "blocks": [
                    {
                        "type": "section",
                        "text": _plain(
                            "提醒可能已处理、过期或预约已变更。请在「我的预约」核对当前状态。"
                        ),
                    }
                ],
            },
        )
    except SlackDeliveryError:
        _LOG.warning("Slack idle warning status unavailable")


def idle_response(
    runtime: SlackIdleRuntime,
    interaction: Interaction,
    payload: dict[str, Any],
    transport: SlackIdleNoticeTransport,
    modal: ModalPublisher,
) -> SlackReply:
    # Only invoked after authenticating the original body and workspace.
    if interaction.type != "block_actions" or len(interaction.actions) != 1:
        raise ValueError("Expected one idle response")
    action = interaction.actions[0]
    choice = next((v for v in _LABELS if action.action_id == _PREFIX + v), None)
    raw = payload["actions"][0]
    notice_id = UUID(action.value or "")
    channel, message, container = (
        payload.get("channel"),
        payload.get("message"),
        payload.get("container"),
    )
    if (
        choice is None
        or action.value != str(notice_id)
        or raw.get("type") != "button"
        or raw.get("block_id") != _PREFIX + str(notice_id)
        or payload.get("team_id", interaction.team.id) != interaction.team.id
        or payload["user"].get("team_id", interaction.team.id) != interaction.team.id
        or not re.fullmatch(r"[UW][A-Z0-9]{1,127}", interaction.user.id)
        or not isinstance(channel, dict)
        or not isinstance(message, dict)
        or not isinstance(container, dict)
        or container.get("type") != "message"
        or container.get("is_ephemeral", False) is not False
        or not isinstance(channel.get("id"), str)
        or not re.fullmatch(r"D[A-Z0-9]{1,127}", channel["id"])
        or not isinstance(message.get("ts"), str)
        or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,12}", message["ts"])
        or channel["id"] != container.get("channel_id")
        or message["ts"] != container.get("message_ts")
    ):
        raise ValueError("Invalid private idle response")
    subject = ExternalSubject(
        provider="slack", namespace=interaction.team.id, external_id=interaction.user.id
    )
    receipt = TransportReceipt(channel_ref=channel["id"], message_ref=message["ts"])
    try:
        summary = runtime.respond(
            subject=subject, notice_id=notice_id, receipt=receipt, choice=choice
        )
    except DomainError as error:
        if error.status not in {403, 404, 409, 410}:
            raise
        # A stale or foreign callback must never edit the original DM.
        return SlackReply(
            {"ok": True},
            after_ack=partial(_unavailable, modal, interaction.trigger_id.get_secret_value())
            if interaction.trigger_id
            else None,
        )
    return SlackReply({"ok": True}, after_ack=partial(transport.feedback, receipt, choice, summary))
