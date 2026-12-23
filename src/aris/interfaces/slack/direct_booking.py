"""Bind explicit private orders and signed review actions to the same immutable preview."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import SecretStr, ValidationError

from aris.core.access.schemas import AccessScope
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import (
    CommandContext,
    CommandRequest,
    CommandResult,
    ConfirmCommand,
    PendingConfirmation,
)
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.intelligence.functional import bind_read_tool
from aris.intelligence.model_workspace_schemas import ModelRunView
from aris.interfaces.slack.direct_contracts import BOOKING_ACTIONS
from aris.modules.nova.group_booking import (
    DirectOrder,
    GroupBookingCommand,
    GroupDecision,
    GroupPreview,
    GroupRequest,
)


@dataclass(frozen=True)
class BookingClick:
    team: str
    user: str
    channel: str
    ts: str
    thread: str
    input_id: UUID
    confirm: bool

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> "BookingClick":
        (action,) = payload["actions"]
        container, message = payload["container"], payload["message"]
        channel, ts = payload["channel"]["id"], message["ts"]
        team = payload["team"]["id"]
        if (
            not isinstance(action["value"], str)
            or not isinstance(container, dict)
            or not isinstance(message, dict)
        ):
            raise ValueError("Unexpected action")
        key = UUID(action["value"])
        if (
            payload["type"] != "block_actions"
            or action["type"] != "button"
            or action["action_id"] not in BOOKING_ACTIONS
            or action["block_id"] != "booking." + str(key)
            or container["type"] != "message"
            or container.get("is_ephemeral", False) is not False
            or channel != container["channel_id"]
            or ts != container["message_ts"]
            or payload["user"].get("team_id", team) != team
            or payload.get("team_id", team) != team
            or not re.fullmatch(r"D[A-Z0-9]{1,127}", channel)
            or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,12}", ts)
        ):
            raise ValueError("Invalid DM receipt")
        return cls(
            team,
            payload["user"]["id"],
            channel,
            ts,
            message.get("thread_ts", ""),
            key,
            action["action_id"] == "aris.direct.book.confirm",
        )


@dataclass(frozen=True)
class Review:
    preview: GroupPreview
    zone: str

    @classmethod
    def capture(cls, run: ModelRunView) -> "Review | None":
        if (
            run.state != "completed"
            or run.purpose not in {"resources", "nova"}
            or run.source_access
        ):
            return None
        reads = [e for e in run.evidence if e.tool == "nova.reservations.create_preview"]
        if not reads or any(e.task or not e.facts for e in reads):
            return None
        facts = [e.facts for e in reads if e.facts]
        zone = facts[0].get("timezone")
        if not isinstance(zone, str) or any(m.get("timezone") != zone for m in facts):
            return None
        try:
            ZoneInfo(zone)
            groups = [GroupPreview.model_validate(m.get("slack_group")) for m in facts]
            base = groups[0].request
            # Some providers emit parallel tool calls. Combine only matching
            # windows and purposes, never an available subset of a failed set.
            if any(
                g.unavailable or g.request.model_copy(update={"gpu_uuids": base.gpu_uuids}) != base
                for g in groups
            ):
                return None
            devices = tuple(d for g in groups for d in g.devices)
            request = GroupRequest.model_validate(
                {**base.model_dump(), "gpu_uuids": [d.gpu_uuid for d in devices]}
            )
            preview = GroupPreview(
                request=request,
                devices=devices,
                generated_at=min(g.generated_at for g in groups),
                unavailable=(),
            )
        except (ValidationError, ValueError, KeyError):
            return None
        return cls(preview, zone)

    def window(self, start: datetime, end: datetime) -> str:
        tz = ZoneInfo(self.zone)
        return " – ".join(t.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z") for t in (start, end))

    def summary(self, window: str) -> str:
        devices = "、".join(f"{d.node_id} · GPU {d.index}" for d in self.preview.devices)
        req = self.preview.request
        return f"{devices}\n{window} · 每张 {req.duration_minutes} 分钟\n用途：{req.purpose}"

    def blocks(self, identifier: str) -> list[dict[str, Any]]:
        req = self.preview.request
        window = (
            "确认时立即开始"
            if req.start_at == "now"
            else self.window(*req.window(self.preview.generated_at))
        )
        text = self.summary(window)
        return [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": f"核对预约 · {len(req.gpu_uuids)} 张 GPU\n{text}\n"
                    "5 分钟内确认，提交时重新检查。若有冲突，整组不创建。",
                },
            },
            {
                "type": "actions",
                "block_id": "booking." + identifier,
                "elements": [
                    {
                        "type": "button",
                        "style": "primary",
                        "action_id": "aris.direct.book.confirm",
                        "value": identifier,
                        "text": {
                            "type": "plain_text",
                            "text": "确认预约" if len(req.gpu_uuids) == 1 else "确认全部预约",
                        },
                    },
                    {
                        "type": "button",
                        "action_id": "aris.direct.book.dismiss",
                        "value": identifier,
                        "text": {"type": "plain_text", "text": "取消"},
                    },
                ],
            },
        ]


class DirectBookings:
    def __init__(self, command: GroupBookingCommand, key: SecretStr) -> None:
        self.tool = bind_read_tool(
            "nova.reservations.create_preview", GroupRequest, GroupPreview, command.preview
        )
        self.commands = CommandService(
            command.service.sessions, [command], confirmation_key=key, clock=command.service.clock
        )

    def decide(
        self,
        actor: ExternalCommandActor,
        owner: UUID,
        run_id: UUID,
        review: Review,
        confirm: bool,
        *,
        order: DirectOrder | None = None,
    ) -> str:
        ctx = CommandContext(
            actor_id=owner, request_id=actor.request_id, idempotency_key="dm-book-" + str(run_id)
        )
        decision = GroupDecision(
            subject=actor.subject,
            run_id=run_id,
            preview=review.preview,
            confirm=confirm,
            order=order,
        )
        req = CommandRequest(
            command="reservation.create_group",
            scope=AccessScope(type="node", id=review.preview.devices[0].node_id),
            parameters=decision.model_dump(mode="json"),
        )
        try:
            result = self.commands.execute(ctx, req)
            if isinstance(result, PendingConfirmation):
                result = self.commands.confirm(
                    ctx, ConfirmCommand(command_id=result.command_id, proof=result.proof)
                )
        except DomainError as error:
            if error.message == "Idempotency key has different content":
                raise
            if error.status == 403:
                return "预约权限已变更，请重新核对。"
            return "无法核对这份预约申请，请重新查询。"
        if not isinstance(result, CommandResult):
            return "这份预约预览已过期，请重新生成。"
        if result.result["status"] == "rejected":
            code = str(result.result["code"])
            reason = result.result["reason"]
            if code == "CONCURRENT_GPU_LIMIT_REACHED":
                return "同时预约的 GPU 数量超过上限，整组均未创建。"
            if "QUOTA" in code:
                return "额度检查未通过，整组均未创建。请核对剩余额度。"
            if reason == "NOTICE_TOO_SHORT":
                return "开始时间已过或离现在太近，整组均未创建。请重新选择时间。"
            if reason == "GPU selection is ambiguous":
                return "未创建预约。请指定要预约的 GPU 编号。"
            if reason == "Booking preview expired":
                return "预约请求已过期，请重新发送。"
            return "时段、设备或规则检查未通过，整组均未创建。请重新查询。"
        if result.result["status"] == "dismissed":
            return "已取消本次预约申请，未创建预约。"
        window = review.window(
            datetime.fromisoformat(str(result.result["start_at"])),
            datetime.fromisoformat(str(result.result["end_at"])),
        )
        return "预约成功\n" + review.summary(window)
