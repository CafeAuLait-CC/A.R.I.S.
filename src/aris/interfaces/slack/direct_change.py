"""Recognize complete owner commands, never model output or fragments of prose."""

import re
from datetime import UTC, date, datetime, time
from typing import Any
from unicodedata import normalize
from uuid import UUID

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
from aris.interfaces.slack.direct_contracts import DirectMessage
from aris.modules.nova.group_change import EditInstruction, EditTarget, GroupChangeCommand

_DAY = r"(?:今天|明天|today|tomorrow|\d{4}-\d{2}-\d{2})"
CLOCK_PATTERN = (
    r"(?:(?:凌晨|早上|上午|中午|下午|晚上)?(?:[01]?\d|2[0-3])(?::[0-5]\d|点(?:半|[0-5]?\d分?)?))"
)
_DEV = r"(?:gpu|显卡|卡)"
_DIGITS = str.maketrans("一二两三四五六七八九", "1223456789")
_PREFIX = (
    r"(?:(?:请|麻烦|帮我|为我|给我|直接|立即|现在|把|将|"
    r"please|my|我的|我|在|的|上|预约的|预订的|预定的|,))*"
)
_CHANGE = (
    r"(?:修改为|修改到|改成|改为|改到|调整到|调整为|设为|推迟到|延长到|提前到|缩短到|延后到|to)"
)
_CANCEL = r"取消|释放|cancel|release"
_QUANTITY = r"[1-8一二两三四五六七八]"


def _target(raw: str) -> EditTarget | None:
    value = re.sub(r"^(?:我的|我|在|的|把|将|the|my)+", "", raw)
    value = re.sub(r"(?:的|上|预约|预订|预定|reservation|booking|,)+$", "", value)
    active = value.startswith(("当前", "正在使用", "进行中", "current"))
    if active:
        value = re.sub(r"^(?:当前|正在使用|进行中|current)(?:的)?", "", value)
    value = re.sub(r"^(?:预约|预订|预定)(?:的|id:?)?", "", value)
    if active and not value and "预约" in raw:
        return EditTarget(active=True)
    if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value):
        return EditTarget(reservation_id=UUID(value), active=active)
    node = r"[a-z][a-z0-9_-]{0,62}?"
    match = re.fullmatch(
        rf"(?:(?P<node>(?!gpu\d|bothgpu){node})(?:上)?(?:的)?)?"
        rf"(?:(?P<count>{_QUANTITY})(?:张|个|块)|(?P<both>both|双))?"
        rf"{_DEV}s?(?P<ids>\d{{1,3}}(?:[,、和及+]|and)(?:{_DEV})?\d{{1,3}}(?:[,、和及+](?:{_DEV})?\d{{1,3}})*|\d{{1,3}})?",
        value,
    )
    if not match:
        if (
            raw.endswith(("预约", "预订", "reservation", "booking"))
            and re.fullmatch(node, value)
            and "gpu" not in value
        ):
            return EditTarget(node=value, active=active)
        return None
    numbers = tuple(map(int, re.findall(r"\d+", match["ids"] or "")))
    count = (
        int(match["count"].translate(_DIGITS))
        if match["count"]
        else 2
        if match["both"]
        else len(numbers)
    )
    if not count or len(numbers) != len(set(numbers)) or (numbers and count != len(numbers)):
        return None
    return EditTarget(node=match["node"], indices=numbers, count=count, active=active)


def local_clock(value: str) -> time:
    hour, *minutes = map(int, re.findall(r"\d+", value))
    if value.startswith(("下午", "晚上", "中午")):
        if not 1 <= hour <= 12 or (hour == 12 and value.startswith("晚上")):
            raise ValueError
        hour = 12 if hour == 12 else hour + 12
    if value.startswith(("凌晨", "早上", "上午")) and hour >= 12:
        raise ValueError
    return time(hour, 30 if "半" in value else minutes[0] if minutes else 0)


def parse_edit(message: DirectMessage, actor: ExternalCommandActor) -> EditInstruction | None:
    raw = normalize("NFKC", message.text).strip().casefold()
    if len(raw) > 360 or re.search(
        r"[?;<>\n]|不|勿|先|别|只|预览|建议|如果|是否|可以|确认|吗|么|"
        r"\b(?:no|not|never|preview|if|only|check|confirm|can|could|should)\b",
        raw,
    ):
        return None
    purpose = re.fullmatch(
        r'(?:请|帮我|给我|为我|直接)*取消(?:我的)?用途(?:是|为|:)?[ ]*[“「"]?'
        r'([a-z0-9_ .一-龥-]{1,100}?)[”」"]?的预约[。.!]?',
        raw,
    )
    if purpose and purpose[1].strip():
        try:
            return EditInstruction(
                subject=actor.subject,
                sent_at=datetime.fromtimestamp(float(message.ts), UTC),
                action="cancel",
                target=EditTarget(purpose=purpose[1].strip()),
            )
        except (ValueError, OverflowError, OSError):
            return None
    text = re.sub(r"(?<=\d)\s+(?=\d)", "|", raw.rstrip("。.!"))
    text = re.sub(r"(\d{4}-\d\d-\d\d)\|(?=\d{1,2}:)", r"\1", text)
    text = re.sub(r"\s+", "", text)
    text = re.sub("^" + _PREFIX, "", text)
    change: dict[str, Any] = {}
    try:
        cancel = re.fullmatch(rf"({_CANCEL})(.+)|(.+?)({_CANCEL})", text)
        if cancel:
            verb = cancel[1] or cancel[4]
            target = _target(cancel[2] or cancel[3])
            change["action"] = "cancel" if verb in ("取消", "cancel") else "release"
        else:
            text = re.sub(r"^(?:修改|调整|change|move|reschedule)", "", text)
            text = re.sub(r"^(延长|缩短)(.+?)到", r"\2\1到", text)
            if text.startswith(("延长", "缩短", "extend", "shorten")):
                text = re.sub(r"\|(?=\d+(?:个)?(?:小时|分钟|hours?|minutes?|h|min)$)", ",", text)
            text = re.sub(
                r"^(延长|缩短|extend|shorten)(.+?)(?=(?:by)?"
                r"(?:[1-9]\d*|[一二两三四五六七八九])(?:个)?(?:小时|分钟|hours?|minutes?|h|min)$)",
                r"\2\1",
                text,
            )
            delta = re.fullmatch(
                r"(.+?)(延长|延后|缩短|提前|extend|shorten)(?:by)?([1-9]\d{0,4}|[一二两三四五六七八九])(?:个)?(小时|分钟|hours?|minutes?|h|min)",
                text,
            )
            if delta:
                if delta[2] in ("提前", "延后") and not delta[1].endswith(("结束时间", "结束时刻")):
                    return None
                target = _target(re.sub(r"(?:结束时间|结束时刻)$", "", delta[1]))
                change["action"] = "extend" if delta[2] in ("延长", "延后", "extend") else "shorten"
                change["minutes"] = int(delta[3].translate(_DIGITS)) * (
                    60 if delta[4] == "小时" or "h" in delta[4] else 1
                )
            else:
                window = re.fullmatch(
                    rf"(.+?)(开始时间|结束时间|开始时刻|结束时刻|start|end|时段)?({_CHANGE})({_DAY})?({CLOCK_PATTERN})(?:(?:至|到|[-–—])({CLOCK_PATTERN}))?",
                    text,
                )
                if not window:
                    return None
                target = _target(window[1])
                boundary, verb, day, first, last = (
                    window[2],
                    window[3],
                    window[4],
                    window[5],
                    window[6],
                )
                if day:
                    change["day"] = (
                        {"今天": "today", "明天": "tomorrow"}.get(day, day)
                        if "-" not in day
                        else date.fromisoformat(day)
                    )
                if (
                    last
                    and boundary in (None, "时段")
                    and verb not in ("延长到", "缩短到", "提前到", "推迟到", "延后到")
                ):
                    change.update(action="move", start=local_clock(first), end=local_clock(last))
                elif (
                    not last
                    and boundary in ("开始时间", "开始时刻", "start")
                    and verb not in ("延长到", "缩短到", "提前到", "推迟到", "延后到")
                ):
                    change.update(action="set_start", start=local_clock(first))
                elif not last and (
                    boundary in ("结束时间", "结束时刻", "end") or verb in ("延长到", "缩短到")
                ):
                    action = {
                        "延长到": "extend",
                        "缩短到": "shorten",
                        "提前到": "shorten",
                        "延后到": "extend",
                        "推迟到": "extend",
                    }.get(verb, "set_end")
                    change.update(action=action, end=local_clock(first))
                else:
                    return None
        if target:
            return EditInstruction(
                subject=actor.subject,
                sent_at=datetime.fromtimestamp(float(message.ts), UTC),
                target=target,
                **change,
            )
    except (ValueError, ValidationError, OverflowError, OSError):
        return None
    return None


_REASONS = {
    "NO_MATCH": "未找到你符合条件的预约，请核对节点和 GPU 编号。",
    "AMBIGUOUS": "无法唯一确定预约，请指定节点和 GPU 编号，或使用预约 ID。",
    "INVALID_TIME": "请核对日期和时间，结束时间须晚于当前时间和开始时间。",
    "EXPIRED": "请求已过期，请重新发送。",
    "NOT_STARTED": "预约尚未开始，如需取消请明确说取消预约。",
    "STARTED": "预约已经开始或新开始时间已过，只能修改未来的时间。",
    "CHANGED": "预约状态已变化，请重新查询。",
    "UNCHANGED": "新时间与原时间相同。",
    "PERMISSION_DENIED": "当前没有相应操作权限。",
}


class DirectChanges:
    def __init__(self, command: GroupChangeCommand, key: SecretStr) -> None:
        self.commands = CommandService(
            command.service.sessions, [command], confirmation_key=key, clock=command.service.clock
        )

    def submit(
        self, actor: ExternalCommandActor, owner: UUID, identifier: UUID, edit: EditInstruction
    ) -> str:
        ctx = CommandContext(
            actor_id=owner,
            request_id=actor.request_id,
            idempotency_key="dm-edit-" + str(identifier),
        )
        request = CommandRequest(
            command="reservation.change_group",
            scope=AccessScope(type="global", id="*"),
            parameters=edit.model_dump(mode="json"),
        )
        try:
            result = self.commands.execute(ctx, request)
            if isinstance(result, PendingConfirmation):
                result = self.commands.confirm(
                    ctx, ConfirmCommand(command_id=result.command_id, proof=result.proof)
                )
        except DomainError:
            return "无法核实本次操作结果，请先查看我的预约。"
        if not isinstance(result, CommandResult):
            return "预约请求已过期，请重新发送。"
        data: dict[str, Any] = result.result
        if data["status"] != "completed":
            return "未更改任何预约。" + _REASONS.get(
                data["reason"], "请检查时段冲突、维护安排或额度。"
            )
        lines = []
        for row in data["changes"]:
            title = {
                "cancelled": "已取消预约",
                "released": "已释放剩余时段",
                "modified": "已修改预约",
            }[row["status"]]
            start, end = (datetime.fromisoformat(row[k]) for k in ("start", "end"))
            lines.append(
                f"{title} · {row['node']} GPU {row['gpu']}\n"
                + (
                    f"释放时间 {end:%Y-%m-%d %H:%M:%S}"
                    if row["status"] == "released"
                    else f"{start:%Y-%m-%d %H:%M:%S} – {end:%Y-%m-%d %H:%M:%S}"
                )
            )
        return "\n".join(lines) + " · " + str(data["timezone"])
