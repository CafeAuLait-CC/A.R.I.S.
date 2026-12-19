"""Small deterministic presentation of approved read results, with original unknowns."""

from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NoticeContent
from aris.intelligence.read_plan import ReadTaskResult
from aris.interfaces.members.general_hardware import GeneralNode
from aris.interfaces.reservations.schemas import LabeledMinePage
from aris.interfaces.usage.personal import PersonalUsageSummary
from aris.modules.nova.own_policy_usage import OwnPolicyUsage
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.schemas import BLOCKING_STATUSES
from aris.modules.reminders.schemas import ReminderPage
from aris.plugins.host import ReadWorkflowResult
from aris.plugins.subscription_schemas import IdleNotice, QuotaMilestone

LABELS = {
    "vega.hardware.general": "GPU 状态",
    "lyra.usage.mine": "本人用量",
    "nova.reservations.mine": "本人预约",
    "nova.reminders.mine": "本人待办提醒",
    "nova.quota.mine": "本人额度",
}


def _hours(microseconds: int) -> str:
    return f"{Decimal(microseconds) / Decimal(3_600_000_000):,.3f} GPU 小时"


def _quota_hours(value: ExactGpuSeconds) -> str:
    return f"{Decimal(value.numerator) / Decimal(value.denominator * 3600):,.3f} GPU 小时"


def _quota_line(quota: OwnPolicyUsage) -> str:
    mode = "本周额度" if quota.mode == "enforced" else "本周试运行额度"
    limit = quota.limit
    ceiling = (
        "尚未配置"
        if limit is None
        else "不限额"
        if limit.kind == "unlimited"
        else f"{Decimal(limit.gpu_seconds) / Decimal(3600):,.3f} GPU 小时"
    )
    prefix = f"{quota.node_id}：{mode} {ceiling}"
    balance = quota.recorded_balance
    if balance is None:
        weighted = quota.recorded_weighted_gpu_seconds
        recorded = _quota_hours(weighted) if weighted is not None else "暂不可用"
        suffix = "" if limit and limit.kind == "unlimited" else "；剩余额度待核实"
        return f"{prefix}；已记录用量 {recorded}{suffix}"

    # Round outwards, never making a saved estimate narrower than the captured bounds.
    def thousandths(value: ExactGpuSeconds) -> Fraction:
        return Fraction(value.numerator * 1000, value.denominator * 3600)

    upper = balance.remaining_upper_bound_gpu_seconds
    lower = balance.captured_remaining_lower_bound_gpu_seconds
    high = ceil(thousandths(upper))
    remaining = f"最多剩余 {Decimal(high) / 1000:,.3f} GPU 小时"
    if not high:
        remaining = "本周额度已用完"
    elif lower is not None:
        low = floor(thousandths(lower))
        span = "" if low == high else f"{Decimal(low) / 1000:,.3f} – "
        remaining = f"预计剩余 {span}{Decimal(high) / 1000:,.3f} GPU 小时"
    return f"{prefix}；已核实使用 {_quota_hours(balance.minimum_used_gpu_seconds)}；{remaining}"


def same_summary(previous: NoticeContent, current: NoticeContent) -> bool:
    """Compare what a recipient sees, except the generated query timestamp."""

    def stable(value: NoticeContent) -> NoticeContent:
        context = value.context
        if context and context[0].startswith("查询于 "):
            context = context[1:]
        return value.model_copy(update={"context": context})

    return stable(previous) == stable(current)


def _pending_page(task: ReadTaskResult) -> ReminderPage:
    if task.tool != "nova.reminders.mine" or task.state != "available" or task.fact is None:
        raise DomainError("TOOL_OUTPUT_INVALID", "Pending reminder result unavailable", 503)
    try:
        page = ReminderPage.model_validate(task.fact.facts)
    except ValidationError:
        raise DomainError("TOOL_OUTPUT_INVALID", "Invalid pending reminders", 503) from None
    if (
        len(page.reminders) > 20
        or (page.next_cursor is not None and len(page.reminders) != 20)
        or any(row.state != "scheduled" for row in page.reminders)
    ):
        raise DomainError("TOOL_OUTPUT_INVALID", "Invalid pending reminders", 503)
    return page


def has_pending_reminders(result: ReadWorkflowResult) -> bool:
    if result.state != "completed" or len(result.tasks) != 1:
        raise DomainError("TOOL_OUTPUT_INVALID", "Reminder query did not complete", 503)
    return bool(_pending_page(result.tasks[0]).reminders)


def agenda_summary(
    name: str, result: ReadWorkflowResult, timezone: str
) -> tuple[NoticeContent, bool]:
    """Use the same filtered owner page for both the private notice and silence decision."""
    if (
        result.plugin_id != "plugin.aris.own_agenda"
        or result.state != "completed"
        or len(result.tasks) != 1
    ):
        raise DomainError("TOOL_OUTPUT_INVALID", "Agenda did not complete", 503)
    task = result.tasks[0]
    if task.tool != "nova.reservations.mine" or task.state != "available" or task.fact is None:
        raise DomainError("TOOL_OUTPUT_INVALID", "Agenda unavailable", 503)
    try:
        page = LabeledMinePage.model_validate(task.fact.facts)
    except ValidationError:
        raise DomainError("TOOL_OUTPUT_INVALID", "Invalid agenda", 503) from None
    rows = page.page.reservations
    more = page.page.next_cursor is not None
    states = {
        "pending": "待确认",
        "confirmed": "已预约",
        "active": "进行中",
        "reclaiming": "回收处理中",
    }
    if (
        len(rows) > 10
        or (more and len(rows) != 10)
        or any(
            row.status not in states or row.start_at >= row.end_at or row.end_at <= result.read_at
            for row in rows
        )
        or len({row.id for row in rows}) != len(rows)
        or list(rows) != sorted(rows, key=lambda r: (r.start_at, str(r.id)))
    ):
        raise DomainError("TOOL_OUTPUT_INVALID", "Inconsistent agenda", 503)
    zone = ZoneInfo(timezone)
    labels = {item.gpu_uuid: item for item in page.labels}
    lines = []
    for row in rows[:3]:
        gpu = labels.get(row.gpu_uuid)
        resource = f"{gpu.node_id} GPU {gpu.index}" if gpu else "设备名称暂不可用"
        start = row.start_at.astimezone(zone)
        end = row.end_at.astimezone(zone)
        fmt = "%m/%d %H:%M:%S" if start.second or end.second else "%m/%d %H:%M"
        if start.utcoffset() != end.utcoffset() or start.fold or end.fold:
            fmt += " %z"
        state = (
            "进行中"
            if row.status == "confirmed" and row.start_at <= result.read_at
            else states[row.status]
        )
        lines.append(f"{resource} · {start.strftime(fmt)} – {end.strftime(fmt)} · {state}")
    if len(rows) > 3:
        lines.append(
            ("另有至少 " if more else "另有 ") + str(len(rows) - 3) + " 笔，请在日历中查看。"
        )
    stamp = result.read_at.astimezone(zone).strftime("%Y/%m/%d %H:%M")
    return NoticeContent(
        title=name,
        summary="\n".join(lines) if lines else "目前没有进行中或即将开始的预约。",
        context=(f"查询于 {stamp} · {timezone}",),
    ), bool(rows)


def idle_notice(result: ReadWorkflowResult, node_id: str, content: NoticeContent) -> IdleNotice:
    if result.state != "completed" or len(result.tasks) != 1:
        raise DomainError("TOOL_OUTPUT_INVALID", "GPU query did not complete", 503)
    task = result.tasks[0]
    if task.tool != "vega.hardware.general" or task.state != "available" or task.fact is None:
        raise DomainError("TOOL_OUTPUT_INVALID", "GPU result unavailable", 503)
    try:
        node = GeneralNode.model_validate(task.fact.facts)
    except ValidationError:
        raise DomainError("TOOL_OUTPUT_INVALID", "Invalid GPU result", 503) from None
    if node.node_id != node_id:
        raise DomainError("PERMISSION_DENIED", "GPU scope changed", 403)
    indices = {gpu.index for gpu in node.gpus}
    if len(indices) != len(node.gpus) or any(i < 0 for i in indices):
        raise DomainError("TOOL_OUTPUT_INVALID", "Invalid GPU indices", 503)
    if node.status == "ONLINE" and node.telemetry_status == "CURRENT" and node.observed_at:
        idle = [gpu.index for gpu in node.gpus if gpu.state == "idle"]
        if idle:
            # The normal summary may show only the first eight devices.
            notice = content.model_copy(
                update={
                    "title": f"{node_id} · 查询时 GPU {idle[0]} 空闲",
                    "context": (*content.context, "仅表示采样时的状态，预约前请核对时段。"),
                }
            )
            return IdleNotice(content=notice, node_id=node_id, state="idle")
        if node.gpus and all(gpu.state == "busy" for gpu in node.gpus):
            return IdleNotice(content=content, node_id=node_id, state="busy")
    if not node.observed_at:
        content = content.model_copy(update={"summary": f"{node_id}：GPU 采样时间未知"})
    return IdleNotice(content=content, node_id=node_id, state="unknown")


def _line(task: ReadTaskResult, read_at: datetime, timezone: str) -> str:
    label = LABELS.get(task.tool, "快捷查询")
    if task.state != "available" or task.fact is None:
        return label + "：暂时无法读取"
    facts = task.fact.facts
    try:
        match task.tool:
            case "vega.hardware.general":
                node = GeneralNode.model_validate(facts)
                status = (
                    "在线"
                    if node.status == "ONLINE"
                    else "离线"
                    if node.status == "OFFLINE"
                    else "未知"
                )
                labels = {"idle": "空闲", "busy": "使用中", "unknown": "未知"}
                fresh = node.status == "ONLINE" and node.telemetry_status == "CURRENT"
                gpus = (
                    "、".join(
                        f"GPU {gpu.index} {labels[gpu.state] if fresh else '未知'}"
                        for gpu in node.gpus[:8]
                    )
                    or "GPU 状态未知"
                )
                suffix = f"；另有 {len(node.gpus) - 8} 张 GPU" if len(node.gpus) > 8 else ""
                return f"{node.node_id}：{status}；{gpus}{suffix}"
            case "lyra.usage.mine":
                usage = PersonalUsageSummary.model_validate(facts)
                period = "今天" if usage.period == "today" else "本周"
                return (
                    f"{usage.node_id}：{period}已记录 {_hours(usage.recorded_microseconds)}"
                    f" · {usage.timezone}"
                )
            case "nova.reservations.mine":
                page = LabeledMinePage.model_validate(facts)
                upcoming = sorted(
                    (
                        row
                        for row in page.page.reservations
                        if row.status in BLOCKING_STATUSES and row.end_at > read_at
                    ),
                    key=lambda row: (row.start_at, str(row.id)),
                )
                if not upcoming:
                    return (
                        f"本人预约：本页暂无未结束预约（共返回 {len(page.page.reservations)} 笔）"
                    )
                reservation_labels = {row.gpu_uuid: row for row in page.labels}
                items = []
                for row in upcoming[:2]:
                    gpu = reservation_labels.get(row.gpu_uuid)
                    resource = f"{gpu.node_id} GPU {gpu.index}" if gpu else "设备名称暂不可用"
                    start = row.start_at.astimezone(ZoneInfo(timezone)).strftime("%m/%d %H:%M")
                    end = row.end_at.astimezone(ZoneInfo(timezone)).strftime("%m/%d %H:%M")
                    items.append(f"{resource} {start}–{end}")
                return f"本人预约：本页未结束 {len(upcoming)} 笔；" + "；".join(items)
            case "nova.reminders.mine":
                reminders = _pending_page(task)
                rows = reminders.reminders
                if not rows:
                    return "本人待办提醒：暂无待办"
                count = ("至少 " if reminders.next_cursor is not None else "") + str(len(rows))
                zone = ZoneInfo(timezone)
                # Never persist or send free text, identifiers or reminder rule details.
                times = "、".join(
                    due.astimezone(zone).strftime("%m/%d %H:%M")
                    for due in sorted(row.due_at for row in rows)[:3]
                )
                return f"本人待办提醒：{count} 条；最早 {min(3, len(rows))} 条时间 {times}"
            case "nova.quota.mine":
                quota = OwnPolicyUsage.model_validate(facts)
                return _quota_line(quota)
    except ValidationError:
        raise DomainError(
            "TOOL_OUTPUT_INVALID", "Scheduled query output is unavailable", 503
        ) from None
    raise DomainError("TOOL_NOT_ALLOWED", "This query cannot be sent on a schedule", 403)


def subscription_summary(
    name: str, result: ReadWorkflowResult, read_at: datetime, timezone: str
) -> NoticeContent:
    lines = tuple(
        line if len(line) <= 220 else line[:219] + "…"
        for task in result.tasks
        for line in (_line(task, read_at, timezone),)
    )
    context = [
        "查询于 "
        + read_at.astimezone(ZoneInfo(timezone)).strftime("%Y/%m/%d %H:%M")
        + " · "
        + timezone
    ]
    if result.state != "completed":
        context.append("部分内容暂时无法读取。")
    if any(task.tool in {"lyra.usage.mine", "nova.quota.mine"} for task in result.tasks):
        context.append("已记录用量为已知部分，不能据此推断完整用量或可预约结论。")
    return NoticeContent(title=name, summary="\n".join(lines), context=tuple(context))


def quota_milestone(result: ReadWorkflowResult, owner: UUID, node: str) -> QuotaMilestone:
    # Compare exact, verified lower bounds. Never use rounded display hours or a booking.
    if result.state != "completed" or len(result.tasks) != 1:
        raise DomainError("TOOL_OUTPUT_INVALID", "Quota query did not complete", 503)
    task = result.tasks[0]
    if task.tool != "nova.quota.mine" or task.state != "available" or task.fact is None:
        raise DomainError("TOOL_OUTPUT_INVALID", "Quota facts are missing", 503)
    try:
        quota = OwnPolicyUsage.model_validate(task.fact.facts)
    except ValidationError:
        raise DomainError("TOOL_OUTPUT_INVALID", "Quota facts are invalid", 503) from None
    if quota.node_id != node or quota.owner_id != owner:
        raise DomainError("PERMISSION_DENIED", "Quota scope changed", 403)
    balance = quota.recorded_balance
    if quota.mode != "enforced" or balance is None or quota.period is None:
        return QuotaMilestone(week_start=None, week_end=None, level="unknown")
    used = balance.minimum_used_gpu_seconds
    ceiling = balance.limit_gpu_seconds * used.denominator
    return QuotaMilestone(
        week_start=quota.period.start_at,
        week_end=quota.period.end_at,
        level="100"
        if used.numerator >= ceiling
        else "80"
        if used.numerator * 5 >= ceiling * 4
        else "below",
    )
