"""Require the user's own words to independently specify the entire proposed order."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from unicodedata import normalize
from uuid import UUID
from zoneinfo import ZoneInfo

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.interfaces.slack.direct_booking import DirectBookings, Review
from aris.interfaces.slack.direct_change import CLOCK_PATTERN, local_clock
from aris.interfaces.slack.direct_contracts import DirectMessage
from aris.modules.nova.group_booking import DirectOrder, GpuTiming, GroupPreview, GroupRequest
from aris.modules.nova.group_change import reservation_wall_time

# Consume the whole instruction. Unknown qualifiers, negations, quoted requests,
# questions, hypothetical use and preview-only instructions cannot authorize a write.
_COUNT = r"[1-8一二两三四五六七八]"
_NUMBERS = str.maketrans("一二两三四五六七八", "122345678")
_SEPARATOR = r"(?:[,、+&和及]|and)"
_DEVICE = r"(?:gpu|显卡|卡)"
_CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_WHEN = rf"(?:(?:今天|明天|后天|today|tomorrow|\d{{4}}-\d\d-\d\d)(?:at)?)?{_CLOCK}"
_DURATION = (
    r"(?:\d{1,5}(?:\.\d{1,2})?|[一二两三四五六七八九十])(?:个)?"
    r"(?:小时|分钟|hours?|hrs?|h|minutes?|mins?|m)"
)
_FILLER = re.compile(
    r"(?:[ ,。!、]|请|帮我|给我|为我|麻烦|在|的|上|从|开始|各自|各|每张(?:卡)?|分别|持续|时长|"
    r"直接|新建|一笔|please|on|each|starting|start|from|at|for|of|the)"
)
_UNSAFE = re.compile(
    r"[?？;；\n<>“”‘’\x60]|不|先|(?<!分)别|勿|禁止|只|确认|预览|建议|取消|如果|假如|能否|是否|吗|么|"
    r"\b(?:do not|don['’]t|not|no|if|preview|confirm|check|cancel|only|maybe|instead)\b",
    re.I,
)


def _minutes(value: str) -> Decimal:
    amount = re.match(r"[\d.]+", value.translate(_NUMBERS).replace("九", "9").replace("十", "10"))
    assert amount
    return Decimal(amount[0]) * (60 if "小时" in value or "h" in value else 1)


def _matches_time(
    value: str, start: datetime | Literal["now"], sent: datetime, zone: ZoneInfo
) -> bool:
    if start == "now":
        return value in ("现在", "立即", "马上", "now", "immediately")
    if not re.fullmatch(_WHEN, value):
        return False
    local = start.astimezone(zone)
    if (
        local.second
        or local.microsecond
        or local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
    ):
        return False
    day = sent.astimezone(zone).date()
    clock = re.search(r"\d{1,2}:\d{2}$", value)
    assert clock
    prefix = value[: clock.start()].removesuffix("at")
    if prefix == local.date().isoformat():
        expected = local.date()
    else:
        offset = {"": 0, "今天": 0, "today": 0, "明天": 1, "tomorrow": 1, "后天": 2}.get(prefix)
        if offset is None:
            return False
        expected = day + timedelta(days=offset)
    return expected == local.date() and clock[0].zfill(5) == local.strftime("%H:%M")


def explicit_order(
    messages: tuple[tuple[str, datetime], ...], review: Review
) -> Literal["indices", "whole_node"] | None:
    """Match one order, optionally completed by consecutive answers in the same DM."""
    req = review.preview.request
    if req.per_gpu:
        return None
    devices = review.preview.devices
    node = devices[0].node_id
    if any(d.node_id != node for d in devices) or not node.isascii():
        return None
    zone = ZoneInfo(review.zone)
    fields: set[str] = set()
    selection: Literal["indices", "whole_node"] = "indices"
    purpose = normalize("NFKC", req.purpose).casefold().strip()
    if purpose and not re.fullmatch(r"[\w ./+\-]{1,256}", purpose):
        return None
    tokens = re.compile(
        rf"(?P<action>预约|预订|book|reserve)|(?P<node>{re.escape(node.casefold())})|"
        rf"(?P<indices>{_DEVICE}\d{{1,3}}(?:{_SEPARATOR}(?:{_DEVICE})?\d{{1,3}}(?![\d:小时分hm]))*)|"
        rf"(?P<total>(?:{_COUNT}(?:张|个|块)?(?:{re.escape(node.casefold())}的?)?{_DEVICE}s?|两卡|双卡|全部{_DEVICE}|所有{_DEVICE}|bothgpus))|"
        rf"(?P<window>{_WHEN}(?:至|到|[-–—]|to){_CLOCK})|"
        rf"(?P<start>现在|立即|马上|now|immediately|{_WHEN})|"
        rf"(?P<duration>{_DURATION})"
    )
    for i, (raw, sent) in enumerate(messages):
        line = normalize("NFKC", raw).strip().casefold()
        if not line or len(line) > 768 or _UNSAFE.search(line):
            return None
        before = fields.copy()
        # Match the actual purpose verbatim. Never let it absorb another instruction.
        if purpose and line.rstrip(".。! ").endswith(purpose):
            prefix = line.rstrip(".。! ")[: -len(purpose)]
            marker = re.search(r"(?:用途(?:是|为)?|用于|用来|做|目的|purpose|for)\s*:?\s*$", prefix)
            if marker or not prefix or re.search(r"[,、 ]$", prefix):
                if "purpose" in fields or re.search(
                    r"预约|预订|改为|改成|推迟|延长|缩短|\b(?:book|reserve)\b", purpose
                ):
                    return None
                fields.add("purpose")
                line = prefix[: marker.start()] if marker else prefix
        line = re.sub(r"(\d{4}-\d\d-\d\d)\s+(?=\d{1,2}:)", r"\1at", line)
        # Preserve numeric boundaries between GPU indices, times and durations.
        line = re.sub(r"(?<=\d)\s+(?=\d)", ",", line)
        line = re.sub(r"\s+", "", line.rstrip("."))
        while line:
            part = tokens.match(line)
            if not part:
                filler = _FILLER.match(line)
                if not filler:
                    return None
                line = line[filler.end() :]
                continue
            field, value = part.lastgroup, part[0]
            if not field or field in fields:
                return None
            fields.add(field)
            if field == "indices":
                given = sorted(map(int, re.findall(r"\d+", value)))
                if given != sorted(d.index for d in devices):
                    return None
            elif field == "total":
                selection = "whole_node"
                if node.casefold() in value:
                    if "node" in fields:
                        return None
                    fields.add("node")
                count = value.translate(_NUMBERS)[0]
                if count.isdigit() and int(count) != len(devices):
                    return None
                if value in {"双卡", "bothgpus"} and len(devices) != 2:
                    return None
            elif field == "window":
                if req.start_at == "now" or fields.intersection({"start", "duration"}):
                    return None
                interval = re.fullmatch(rf"({_WHEN})(?:至|到|[-–—]|to)({_CLOCK})", value)
                assert interval
                start, end = req.window(sent, req.gpu_uuids[0])
                if (
                    not _matches_time(interval[1], start, sent, zone)
                    or start.astimezone(zone).date() != end.astimezone(zone).date()
                    or not _matches_time(interval[2], end, start, zone)
                ):
                    return None
                fields.remove("window")
                fields.update({"start", "duration"})
            elif field == "duration" and _minutes(value) != req.duration_minutes:
                return None
            elif field == "start" and not _matches_time(value, req.start_at, sent, zone):
                return None
            line = line[part.end() :]
        if fields == before or (i == 0 and "action" not in fields):
            return None
    target = "indices" if selection == "indices" else "total"
    required = {"node", "action", target, "start", "duration"}
    if purpose:
        required.add("purpose")
    if fields != required:
        return None
    return selection


# Complete per-card instructions can take the signed inbox route without an
# inference round trip. A time with no date means today, never "next occurrence".
_IMMEDIATE = r"(?:(?:从)?(?:现在|马上|立即)(?:开始)?(?:的)?|(?:from)?now)"
_BREAK = r"[,。;、.]+"
_PER_CARD = re.compile(
    rf"(?:gpu|卡|显卡)(?P<index>\d{{1,3}})[:|]?(?P<now>{_IMMEDIATE})?"
    rf"(?:(?:预约|用|持续|for)?(?P<duration>{_DURATION})|"
    rf"(?:到|至|直到|until)(?P<day>今天|明天|today|tomorrow)?(?P<clock>{CLOCK_PATTERN}))",
    re.I,
)


@dataclass(frozen=True)
class CardPeriod:
    index: int
    minutes: int | None
    deadline: time | None
    tomorrow: bool


@dataclass(frozen=True)
class SplitOrder:
    node: str
    sent: datetime
    purpose: str
    periods: tuple[CardPeriod, ...]

    def submit(
        self, bookings: DirectBookings, actor: ExternalCommandActor, owner: UUID, identifier: UUID
    ) -> str:
        try:
            zone, devices = bookings.command.owner_devices(
                actor, owner, self.node, tuple(p.index for p in self.periods)
            )
            tz = ZoneInfo(zone)
            today = self.sent.astimezone(tz).date()
            timings = []
            for period, device in zip(self.periods, devices, strict=True):
                end = None
                if period.deadline:
                    day = today + timedelta(days=int(period.tomorrow))
                    end = reservation_wall_time(day, period.deadline, tz)
                timings.append(
                    GpuTiming(gpu_uuid=device.gpu_uuid, duration_minutes=period.minutes, end_at=end)
                )
            request = GroupRequest(
                gpu_uuids=tuple(d.gpu_uuid for d in devices),
                start_at="now",
                per_gpu=tuple(timings),
                purpose=self.purpose,
            )
            # Stable, event-relative input. The write path validates each
            # window under lock, using only the service clock for "now".
            preview = GroupPreview(
                request=request, devices=devices, generated_at=self.sent, unavailable=()
            )
            return bookings.decide(
                actor,
                owner,
                identifier,
                Review(preview, zone),
                True,
                order=DirectOrder(sent_at=self.sent, selection="indices", timezone=zone),
            )
        except DomainError as error:
            if error.message == "INVALID_TIME":
                return "指定的本地时间不存在或有歧义，未创建预约。请换一个时间。"
            if error.message == "GPU selection is ambiguous":
                return "未创建预约，请核对节点和 GPU 编号。"
            return "无法核实预约结果，请先查看我的预约。"


def split_order(message: DirectMessage) -> SplitOrder | None:
    raw = normalize("NFKC", message.text).strip().rstrip("。.!").strip()
    if (
        not raw
        or len(raw) > 768
        or _UNSAFE.search(raw.replace("; ", ",").replace(";", ",").replace("\n", ","))
    ):
        return None
    purpose = re.search(
        r"(?:用途(?:都|均)?(?:是|为)?|用于|purpose)\s*:?\s*([\w ./+\-]{1,256})$", raw, re.I
    )
    if purpose and (
        not purpose[1].strip()
        or re.search(
            r"预约|预订|改成|推迟|缩短|延长|\bgpu\s*\d|\b(?:book|reserve)\b", purpose[1], re.I
        )
    ):
        return None
    instruction = raw[: purpose.start()] if purpose else raw
    text = re.sub(r"(?<=\d)\s+(?=\d)", "|", instruction.casefold().replace("\n", ","))
    text = re.sub(r"\s+", "", text).strip(",。;、.")
    header = re.match(
        rf"(?:(?:帮我|请|给我|为我|直接|麻烦|please))*(?:预约|预订|book|reserve)(?:在)?"
        rf"(?P<node>[a-z][a-z0-9_-]{{0,62}}?)(?:的|上)?[:,]?(?P<now>{_IMMEDIATE})?[,、]?(?=gpu|卡|显卡)",
        text,
    )
    if not header:
        return None
    text = text[header.end() :]
    common = re.search(rf"{_BREAK}(?:都|均|一起)?{_IMMEDIATE}$", text)
    if common:
        text = text[: common.start()]
    periods = []
    try:
        for clause in re.split(r"[,。;、]+|\.(?=gpu|显卡|卡)", text):
            part = _PER_CARD.fullmatch(clause)
            if not part or not (header["now"] or common or part["now"]):
                return None
            amount = _minutes(part["duration"]) if part["duration"] else None
            if amount is not None and (not 1 <= amount <= 366 * 1440 or int(amount) != amount):
                return None
            periods.append(
                CardPeriod(
                    int(part["index"]),
                    int(amount) if amount else None,
                    local_clock(part["clock"]) if part["clock"] else None,
                    part["day"] in ("明天", "tomorrow"),
                )
            )
        if not 2 <= len(periods) <= 8 or len(set(p.index for p in periods)) != len(periods):
            return None
        return SplitOrder(
            header["node"],
            datetime.fromtimestamp(float(message.ts), UTC),
            purpose[1].strip() if purpose else "",
            tuple(periods),
        )
    except (ValueError, OverflowError, OSError):
        return None
