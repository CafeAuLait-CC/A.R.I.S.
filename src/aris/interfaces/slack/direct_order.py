"""Require the user's own words to independently specify the entire proposed order."""

import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from unicodedata import normalize
from zoneinfo import ZoneInfo

from aris.interfaces.slack.direct_booking import Review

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
    devices = review.preview.devices
    node = devices[0].node_id
    if any(d.node_id != node for d in devices) or not node.isascii():
        return None
    zone = ZoneInfo(review.zone)
    fields: set[str] = set()
    selection: Literal["indices", "whole_node"] = "indices"
    purpose = normalize("NFKC", req.purpose).casefold().strip()
    if not purpose or not re.fullmatch(r"[\w ./+\-]{1,256}", purpose):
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
        if line.rstrip(".。! ").endswith(purpose):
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
                start, end = req.window(sent)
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
    if fields != {"node", "action", target, "start", "duration", "purpose"}:
        return None
    return selection
